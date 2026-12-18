"""速卖通全托管刊登编辑和待发布回查。"""

import asyncio
import base64
from hashlib import sha256
import logging
import os
from time import monotonic
from uuid import uuid4
import re
from contextlib import suppress
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

import httpx
from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout
from playwright.async_api import expect

from app.plugin.module_product.dianxiaomi_workflow import (
    MATERIAL_ALIASES,
    ListingImage,
    ListingIncomplete,
    ListingIssue,
    PageResultUnknown,
    PendingListing,
)

from .dianxiaomi_page import DOMAINS, MAIN_ROWS, DianxiaomiPages, watch_notices
from .jit_warehouse import choose_jit_warehouse
from .upload_diagnostics import UploadTrace, image_id

PENDING_PATH = "/web/smtChoice/offline"
EDIT_PATH = "/web/smtChoice/edit"
SAVE_PATH = "/api/choiceProduct/add.json"
PENDING_BUTTON = "保存并移入待发布"
CONFIRM = re.compile(r"确\s*定")
FIELD_SELECTOR = ".ant-form-item:visible,.d-form-item:visible"
COMMON_ATTRIBUTES = (
    ("品牌(Brand Name)", None), ("高关注化学品", "无"), ("产地（国家或地区）", "中国大陆"),
    ("是否性暗示", "否"), ("是否暴露图片", "否"),
)
COMPLIANCE = ("欧盟责任人", "土耳其责任人", "品牌制造商")
GALLERY_MODULE = ".productMainImgModule:visible"
GALLERY_CARDS = ".img-list .single-image.img-item"
EDITOR_LOADING = (
    ".ant-spin-spinning:visible, .vxe-loading.is--visible:visible, "
    ".d-loading:visible, img[src*='loading' i]:visible, [aria-busy='true']:visible"
)


def image_key(url: str) -> str:
    # 店小秘可能代理缩略图，保留可识别的同一源图文件名。
    path = unquote(urlsplit(url).path)
    key = re.search(r"O1CN[A-Za-z0-9_]+\.(?:jpg|jpeg|png|webp)", path, re.I)
    return key.group(0).casefold() if key else PurePosixPath(path).name.casefold()


def option_label(value: str) -> str:
    return re.sub(r"\s+", "", value).replace("（", "(").replace("）", ")").casefold()



async def select_by_category_id(page, rule, dialog):
    """用 ID 查店小秘当前类目，在可见搜索结果中按完整路径确认，校验实际请求的 ID。"""
    leaf_id = rule.leaf_id
    try:
        response = await page.request.post(
            "https://www.dianxiaomi.com/api/choiceCategory/getByCategoryId.json",
            form={"categoryId": leaf_id}, timeout=10000, max_redirects=0,
        )
        data = await response.json()
        info = data.get("data")
        if not info or str(info["categoryId"]) != leaf_id or int(info["isLeaf"]) != 1:
            raise ListingIncomplete(ListingIssue(field="产品分类", message=f"平台未确认末级类目 ID {leaf_id}，请重新同步"))
        name = info["categoryName"]
        path = info["nodePath"]
        await dialog.get_by_placeholder("搜索分类名称").fill(name)
        async with page.expect_response(
            lambda r: urlsplit(r.url).path == "/api/choiceCategory/searchCategory.json", timeout=12000
        ) as result:
            await dialog.get_by_text("搜索", exact=True).click()
        hits = (await (await result.value).json())["data"]
        matches = [row for row in hits if row["nodePath"] == path]
        if len(matches) > 1 or (matches and str(matches[0]["categoryId"]) != leaf_id):
            raise ListingIncomplete(ListingIssue(field="产品分类", message="同路径分类 ID 存在歧义，未保存，请人工确认"))
        if not matches:
            return False
    except (BrowserError, ValueError, KeyError, TypeError, AttributeError):
        return False
    item = dialog.locator(".search-result-item").filter(has_text=re.compile("^" + re.escape(path) + "$"))
    if not await item.count():
        with suppress(BrowserTimeout):
            await item.first.wait_for(timeout=3000)
    if await item.count() != 1:
        return False
    async with page.expect_response(
        lambda r: urlsplit(r.url).path == "/api/choiceCategory/getByCategoryId.json", timeout=15000
    ) as applied:
        await item.click()
    try:
        actual = (await (await applied.value).json()).get("data") or {}
    except (ValueError, AttributeError) as exc:
        raise ListingIncomplete(ListingIssue(field="产品分类", message="分类接口未返回有效结果")) from exc
    if str(actual.get("categoryId")) != leaf_id:
        raise ListingIncomplete(ListingIssue(field="产品分类", message="店小秘选中 ID 与映射不符，未保存"))
    await dialog.wait_for(state="hidden")
    return True


async def select_path(page, rule):
    await page.get_by_text(re.compile(r"^(选择|更换)分类$")).filter(visible=True).click()
    dialog = page.get_by_role("dialog").filter(has_text="选择类目", visible=True)
    parts = [v.strip() for v in rule.path.split(">")]
    if rule.leaf_id:
        if await select_by_category_id(page, rule, dialog):
            return parts[-1]
        # 搜索无匹配时重新打开分类树，避免在搜索结果页点击同名分类。
        if await dialog.is_visible():
            await dialog.get_by_text("关闭", exact=True).click()
            await dialog.wait_for(state="hidden")
        await page.get_by_text(re.compile(r"^(选择|更换)分类$")).filter(visible=True).click()
    for part in parts:
        await dialog.get_by_title(part, exact=True).click()
    active = dialog.locator(".categories-item.active .categories-item-name")
    await expect(active).to_have_text(parts)
    await dialog.get_by_text("选择", exact=True).click()
    await dialog.wait_for(state="hidden")
    return parts[-1]


async def select_variant_topics(page, rows):
    """按来源行顺序分配平台选项，不按 SKU 数量或主题名称推断。"""
    count = await rows.count()
    if count > 2:
        raise ListingIncomplete(ListingIssue(field="变种主题", message=f"共 {count} 行，仅支持 1 至 2 行，请人工处理"))
    selected = []
    for index in range(count):
        row = rows.nth(index)
        try:
            await row.locator(".ant-select-selector").click()
            options = page.locator(".ant-select-dropdown:visible .ant-select-item-option:visible")
            await options.first.wait_for()
            candidates = await options.locator(".ant-select-item-option-content").all_inner_texts()
            position = topic_position(index, candidates, selected)
            option = options.nth(position)
            if "ant-select-item-option-disabled" in (await option.get_attribute("class") or ""):
                raise ListingIncomplete(ListingIssue(field="变种主题", message=f"第 {index+1} 行目标选项不可用，未保存"))
            target = candidates[position].strip()
            await option.click()
            await expect(row.locator(".ant-select-selection-item")).to_have_text(target)
            selected.append(target)
        except (BrowserError, AssertionError) as exc:
            raise ListingIncomplete(ListingIssue(
                field="变种主题", message=f"第 {index+1} 行选择或回显失败（{type(exc).__name__}），未保存"
            )) from exc
    if await rows.count() != count:
        raise ListingIncomplete(ListingIssue(field="变种主题", message="选择期间行数变化，未保存"))
    for index, target in enumerate(selected):
        await expect(rows.nth(index).locator(".ant-select-selection-item")).to_have_text(target)


def topic_position(index, labels, selected):
    labels = [label.strip() for label in labels]
    # 部分下拉框会移除第一行已选的选项，剩余首项即原第二项。
    position = 0 if index == 0 or selected[0] not in labels else 1
    if position >= len(labels) or not labels[position] or labels[position] in selected:
        raise ListingIncomplete(ListingIssue(
            field="变种主题", message=f"第 {index+1} 行缺少独立的目标选项，未保存"
        ))
    return position


class CategoryProductNotLoaded(ListingIncomplete):
    """No product/shop row is available yet on the category mapping page."""


async def prepare_category(page, listing, shop_name):
    """选择平台分类并按行对应变种主题。"""
    shop = page.get_by_text(f"「{shop_name}」", exact=True)
    try:
        await shop.wait_for(timeout=15000)
    except BrowserTimeout as exc:
        if not await page.get_by_text(re.compile(r"^「[^」]+」$")).count():
            raise CategoryProductNotLoaded(ListingIssue(
                field="分类对应", message="分类页 15 秒内未加载商品和店铺，未保存",
            )) from exc
        raise ListingIncomplete(ListingIssue(
            field="分类对应", message="分类页已有店铺信息，但目标店铺未确认，未保存",
        )) from exc
    rule = listing.category_mapping
    stage = "核对目标店铺"
    try:
        if await shop.count() != 1:
            raise ListingIncomplete(ListingIssue(field="分类对应", message="目标店铺匹配不唯一，未保存"))
        if rule:
            stage = f"选择配置路径 {rule.path}"
            leaf = await select_path(page, rule)
            await page.locator("#app").get_by_text(rule.path, exact=True).wait_for()
        else:
            stage = "自动识别分类，等待首个成人用品推荐"
            await asyncio.sleep(1)
            await page.get_by_text("自动识别分类", exact=True).click()
            dlg = page.get_by_role("dialog").filter(has_text="推荐分类", visible=True)
            choices = dlg.locator(".ant-radio-wrapper:visible")
            await choices.first.wait_for(timeout=30000)
            candidate = choices.filter(has_text=re.compile(r"Sex\s+Products|成人用品", re.I)).first
            if not await candidate.count():
                raise ListingIncomplete(ListingIssue(field="产品分类", message="推荐中没有成人用品类目，请配置类目映射"))
            leaf = (await candidate.inner_text()).split(">")[-1].strip()
            await candidate.click()
            await dlg.get_by_role("button", name=CONFIRM).click()
        await page.get_by_text("更换分类", exact=True).wait_for()
        stage = "等待 1688 变种主题"
        rows = page.locator("td[data-column-index='1']:visible .ant-select-selector").locator("xpath=ancestor::tr[1]")
        if len(listing.variants) > 1:
            await rows.first.wait_for(timeout=15000)
        else:
            with suppress(BrowserTimeout):
                await rows.first.wait_for(timeout=2500)
        stage = "核对变种主题"
        await select_variant_topics(page, rows)
        return leaf
    except (BrowserError, AssertionError) as exc:
        raise ListingIncomplete(ListingIssue(field="分类对应", message=f"{stage[:170]} 未确认，未保存（{type(exc).__name__}）")) from exc


async def next_editor(page):
    # 店小秘可能在当前页跳转，也可能另开编辑页。
    opened = []
    def on_page(tab):
        track_editor(tab)
        opened.append(tab)
    page.context.on("page", on_page)
    try:
        await page.get_by_text("保存，下一步", exact=True).click()
        until = monotonic() + 30
        while monotonic() < until:
            for tab in [page, *opened]:
                url = urlsplit(tab.url)
                if not tab.is_closed() and url.hostname in DOMAINS and url.path == EDIT_PATH:
                    return tab
            await asyncio.sleep(.2)
        raise PageResultUnknown("分类已提交，未检测到产品编辑页，请核对采集箱")
    finally:
        page.context.remove_listener("page", on_page)


class AliexpressPendingPages(DianxiaomiPages):
    def __init__(self, page, draft_names):
        super().__init__(page, draft_names)
        self.pending_fields = {}
        self.confirmed_skus = {}
        self.categories = {}
        self.editor_stage = ""
        self.editor_progress = lambda stage: None

    def mark_editor_stage(self, stage):
        self.editor_stage = stage
        self.editor_progress(stage)

    async def find_pending(self, source_url, shop):
        expected = self.pending_fields.pop((source_url, shop), None)
        # Retry the read only. A second list hit alone is never proof that the editor saved the changes.
        for delay in ((0, 2, 5) if expected is not None else (0, 2)):
            if delay:
                await asyncio.sleep(delay)
            try:
                return await self._read_pending(source_url, shop, expected)
            except PageResultUnknown as exc:
                if expected is None:
                    # Retry a stalled preflight once. A valid empty list is already definitive.
                    if delay or not isinstance(exc.__cause__, (TimeoutError, BrowserTimeout)):
                        raise
                elif delay == 5:
                    raise

    async def _read_pending(self, source_url, shop, expected):
        stage = "待发布列表"
        try:
            record = await self._find_claim(source_url, shop, PENDING_PATH)
            if expected is None:
                return record
            if not record:
                raise PageResultUnknown("保存后尚未查到待发布记录")
            listing, category, compliance, warehouses, saved_images = expected
            if saved_images.get("record_id", record) != record:
                raise PageResultUnknown("待发布记录已变更")
            stage = "待发布编辑页"
            editor = await self.open_editor(source_url, shop, record)
            screenshots = getattr(self, "failure_screenshots", None)
            before = await screenshots.before(editor) if screenshots else None
            try:
                form = ListingForm(editor, getattr(self, "failure_screenshots", None))
                await form.verify_identity(self.draft_names[shop], source_url)
                recheck_gallery = saved_images.pop("gallery_recheck", False)
                if saved_images.get("gallery_guard"):
                    form.saved_images.update(gallery_guard=True, verified_gallery=saved_images.get("verified_gallery"))
                    try:
                        await form.check_gallery_before_save(readback=True)
                    except ListingIncomplete:
                        if screenshots:
                            await screenshots.failed(editor, "待发布主图库首次回查", before)
                        recheck_gallery = True
                if recheck_gallery:
                    stage = "图片替换回查"
                    if await form.reconcile_saved_gallery(listing, saved_images):
                        await editor.close()
                        if await self._find_claim(source_url, shop, PENDING_PATH) != record:
                            raise PageResultUnknown("替换主图后待发布记录已变更")
                        editor = await self.open_editor(source_url, shop, record)
                        before = await screenshots.before(editor) if screenshots else None
                        form = ListingForm(editor, getattr(self, "failure_screenshots", None))
                        await form.verify_identity(self.draft_names[shop], source_url)
                if saved_images.get("gallery_guard"):
                    form.saved_images.update(gallery_guard=True, verified_gallery=saved_images.get("verified_gallery"))
                    await form.check_gallery_before_save(readback=True)
                # Consume the write permission before attempting repair. Read retries cannot save twice.
                if saved_images.pop("repair_allowed", False):
                    stage = "规格图补传"
                    if await form.repair_missing_images(listing, saved_images):
                        await editor.close()
                        if await self._find_claim(source_url, shop, PENDING_PATH) != record:
                            raise PageResultUnknown("补图后待发布记录已变更")
                        editor = await self.open_editor(source_url, shop, record)
                        before = await screenshots.before(editor) if screenshots else None
                        form = ListingForm(editor, getattr(self, "failure_screenshots", None))
                        await form.verify_identity(self.draft_names[shop], source_url)
                stage = "待发布字段"
                await form.verify_saved(listing, compliance, warehouses, saved_images)
                self.confirmed_skus[source_url, shop] = saved_images.get("confirmed_skus", set())
                if category:
                    try:
                        await expect(form.category_selection()).to_have_text(category_pattern(category), timeout=10000)
                    except AssertionError as exc:
                        raise ListingIncomplete(ListingIssue(field="产品分类", message="待发布中未确认保存的类目")) from exc
            except Exception:
                if screenshots:
                    await screenshots.failed(editor, stage, before)
                raise
            finally:
                with suppress(BrowserError):
                    await editor.close()
            return record
        except BrowserError as exc:
            raise PageResultUnknown(f"{stage}回查未就绪（{type(exc).__name__}）") from exc

    async def open_editor(self, source_url, shop, record, listing=None, *, retry_empty_category=True):
        row = self._source_rows(source_url).and_(self.page.locator(MAIN_ROWS)).filter(
            has=self.page.get_by_text(f"「{self.draft_names[shop]}」", exact=True)
        )
        if await row.count() != 1 or await row.get_attribute("rowid") != record:
            raise PageResultUnknown("无法唯一定位待编辑商品")
        async with self.page.context.expect_page(predicate=track_editor, timeout=30000) as opened:
            await row.get_by_text("编辑", exact=True).click()
            if listing is not None:
                prompt = self.page.get_by_role("dialog").filter(has_text="跳过，去编辑产品", visible=True)
                deadline = monotonic() + 20
                while monotonic() < deadline and not opened.is_done():
                    if await prompt.count():
                        await prompt.get_by_role("button", name="编辑分类", exact=True).click()
                        break
                    await asyncio.sleep(.2)
        editor = await opened.value
        screenshots = getattr(self, "failure_screenshots", None)
        before = await screenshots.before(editor) if screenshots else None
        try:
            await watch_notices(editor)
            editor.set_default_timeout(8000)
            await editor.wait_for_url(lambda u: urlsplit(u).hostname in DOMAINS and
                                      urlsplit(u).path in (EDIT_PATH, "/web/modifyCategory"))
            if urlsplit(editor.url).path == "/web/modifyCategory":
                if listing is None:
                    raise PageResultUnknown("回查时意外进入分类对应页，未修改")
                leaf = await prepare_category(editor, listing, self.draft_names[shop])
                target = await next_editor(editor)
                if target is not editor:
                    await editor.close()
                    editor = target
                    await watch_notices(editor)
                    editor.set_default_timeout(8000)
                editor.mapped_leaf = leaf
            return editor
        except CategoryProductNotLoaded as exc:
            if screenshots:
                await screenshots.failed(editor, "分类对应", before)
            if retry_empty_category:
                self.mark_editor_stage("分类页未加载商品，重开原采集箱记录")
                await editor.close()
                return await self.open_editor(source_url, shop, record, listing, retry_empty_category=False)
            evidence = await ListingForm(editor, getattr(self, "failure_screenshots", None)).category_screenshot()
            await editor.close()
            raise ListingIncomplete(
                ListingIssue(field="分类对应", message="重开原记录后分类页仍未加载商品和店铺，未保存"),
                ListingIssue(field="分类对应现场", message=evidence),
            ) from exc
        except ListingIncomplete as exc:
            if screenshots:
                await screenshots.failed(editor, "分类对应", before)
            evidence = await ListingForm(editor, getattr(self, "failure_screenshots", None)).category_screenshot()
            await editor.close()
            raise ListingIncomplete(*exc.issues, ListingIssue(field="分类对应现场", message=evidence)) from exc
        except Exception:
            if screenshots:
                await screenshots.failed(editor, "打开编辑页", before)
            if not editor.is_closed():
                await editor.close()
            raise

    async def save_pending(self, source_url, shop, listing: PendingListing):
        self.mark_editor_stage("定位采集箱记录")
        record = await self.find_claim(source_url, shop)
        if not record:
            raise PageResultUnknown("采集箱记录已变化")
        return await self._save_editor(source_url, shop, listing, record, PENDING_BUTTON)

    async def save_existing_pending(self, source_url, shop, listing: PendingListing, record_id: str):
        return await self._save_editor(source_url, shop, listing, record_id, "保存")

    async def save_existing_claim(self, source_url, shop, listing: PendingListing, record_id: str):
        return await self._save_editor(source_url, shop, listing, record_id, PENDING_BUTTON)

    async def _save_editor(self, source_url, shop, listing, record, button):
        editor = None
        try:
            self.mark_editor_stage("打开编辑页")
            editor = await self.open_editor(source_url, shop, record, listing if button == PENDING_BUTTON else None)
            form = ListingForm(editor, getattr(self, "failure_screenshots", None))
            form.report_stage = self.mark_editor_stage
            self.mark_editor_stage("核对编辑页身份")
            try:
                await form.verify_identity(self.draft_names[shop], source_url)
            except PageResultUnknown as exc:
                if button != "保存" or "TimeoutError" not in str(exc):
                    raise
                await editor.close()
                self.mark_editor_stage("重新打开编辑页")
                editor = await self.open_editor(source_url, shop, record)
                form = ListingForm(editor, getattr(self, "failure_screenshots", None))
                form.report_stage = self.mark_editor_stage
                self.mark_editor_stage("重新核对编辑页身份")
                await form.verify_identity(self.draft_names[shop], source_url)
            if getattr(editor, "mapped_leaf", None):
                form.keep_category = True
                form.native_mapping = True
            if button == "保存":
                form.existing_pending = True
                # A populated title may appear before the saved category. Never replace it with a recommendation.
                form.keep_category = True
            _, compliance = await form.fill(listing)
            self.mark_editor_stage("保存前核对英文主图")
            before_gallery_check = await form.before_action(gallery=True)
            try:
                await form.require_gallery_replacement(listing)
            except Exception:
                await form.failed_action("保存前核对英文主图", before_gallery_check, gallery=True)
                raise
            selection = form.category_selection()
            category = ""
            with suppress(BrowserError):
                if await selection.count() == 1:
                    category = (await selection.inner_text(timeout=2000)).strip()
            if category:
                self.categories[source_url, shop] = category
            self.pending_fields[source_url, shop] = (listing, category, compliance, form.stock_warehouses, form.saved_images)
            try:
                self.mark_editor_stage("提交保存并等待响应")
                await form.save_with_dimensions(button)
                if listing.localized_images and listing.variants:
                    form.saved_images.update(record_id=record, repair_allowed=True)
            except ListingIncomplete as exc:
                raise ListingIncomplete(*form.issues, *exc.issues) from exc
            except (PageResultUnknown, BrowserError) as exc:
                raise PageResultUnknown("保存响应未能确认", issues=tuple(
                    issue.model_dump() for issue in form.issues
                )) from exc
            return tuple(issue.model_dump() for issue in form.issues)
        except ListingIncomplete:
            self.pending_fields.pop((source_url, shop), None)
            raise
        except BrowserError as exc:
            raise PageResultUnknown("编辑页响应异常，须回查待发布") from exc
        finally:
            if editor is not None and not editor.is_closed():
                with suppress(BrowserError):
                    await editor.close()


def detail_link(url):
    if not isinstance(url, str) or len(url) > 4096 or not url.startswith("https://"):
        return False
    try:
        parsed = urlsplit(url)
        return bool(parsed.hostname and not parsed.username and not parsed.password
                    and not any(c.isspace() for c in url))
    except ValueError:
        return False


def category_pattern(leaf):
    leaf = leaf.translate(str.maketrans("（）", "()")).strip()
    match = re.fullmatch(r"(.+?)\s*\(([^()]+)\)", leaf)
    labels = [leaf]
    if match:
        first, second = (part.strip() for part in match.groups())
        labels.extend([first, second, f"{second}({first})"])
    patterns = [r"\s*".join(map(re.escape, re.sub(r"\s+", "", label))) for label in labels]
    return re.compile(r"^\s*(?:" + "|".join(patterns).replace(r"\(", "[（(]").replace(r"\)", "[）)]") + r")\s*$", re.I)


class EditorActivity:
    def __init__(self, page):
        self.pending = set()
        self.changed = asyncio.Event()
        page.on("request", self.start)
        page.on("requestfinished", self.end)
        page.on("requestfailed", self.end)

    def start(self, request):
        url = urlsplit(request.url)
        if url.hostname in DOMAINS and url.path.startswith(("/api/choiceProduct/", "/api/choiceCategory/")):
            self.pending.add(request)
            self.changed.set()

    def end(self, request):
        if request in self.pending:
            self.pending.remove(request)
            self.changed.set()

    async def settle(self, overlay):
        async with asyncio.timeout(20):
            while True:
                self.changed.clear()
                if self.pending:
                    await self.changed.wait()
                    continue
                await overlay.wait_for(state="hidden", timeout=15000)
                await asyncio.sleep(1)
                if not await overlay.count() and not self.changed.is_set():
                    return


def track_editor(page):
    # Attach when the tab opens, before the optional skip prompt finishes.
    page.dxm_activity = EditorActivity(page)
    return True


class ForecastTrace:
    """Observe only category prediction. Never log request parameters or bodies."""

    def __init__(self, page):
        self.page = page
        self.request = None
        self.status = "未观察到推荐请求"
        self.events = (("request", self.start), ("response", self.response),
                       ("requestfailed", self.failed), ("requestfinished", self.finished))

    def start(self, request):
        url = urlsplit(request.url)
        if url.hostname in DOMAINS and url.path == "/api/choiceProduct/getForecastCategoryList.json":
            self.request = request
            self.started = monotonic()
            self.status = "推荐请求已发起，未收到响应头"

    def response(self, response):
        if response.request is self.request:
            self.status = f"推荐接口 HTTP {response.status}，响应体未完成"

    def finished(self, request):
        if request is self.request:
            self.status = self.status.replace("响应体未完成", "响应完成")
            self.done()

    def failed(self, request):
        if request is self.request:
            code = re.search(r"net::ERR_[A-Z_]+", request.failure or "")
            self.status = "推荐请求失败 " + (code[0] if code else "未知网络错误")
            self.done()

    def done(self):
        self.status += f"，耗时 {monotonic()-self.started:.2f} 秒"
        logging.getLogger(__name__).info("dx category %s", self.status)

    def __enter__(self):
        for event, callback in self.events:
            self.page.on(event, callback)
        return self

    def __exit__(self, *args):
        for event, callback in self.events:
            self.page.remove_listener(event, callback)


class ListingForm:
    def __init__(self, page, failure_screenshots=None):
        self.package_codes = []
        self.empty_packages = {}
        self.stock_warehouses = {}
        self.saved_images = {}
        self.gallery_cache = {}
        self.original_upload_hashes = {}
        self.gallery_read_failures = {}
        self.report_stage = lambda stage: None
        self.keep_category = False
        self.native_mapping = False
        self.existing_pending = False
        self.identity = None
        self.reload_error = None
        self.issues = []
        self.page = page
        self.failure_screenshots = failure_screenshots
        self.options = page.locator(".ant-select-item-option-content:visible")

    async def before_action(self, *, gallery=False, target=None):
        if self.failure_screenshots:
            target = self.page.locator(GALLERY_MODULE) if gallery else target
            return await self.failure_screenshots.before(self.page, target=target)
        return None

    async def failed_action(self, stage, before, *, gallery=False, target=None):
        if self.failure_screenshots:
            target = self.page.locator(GALLERY_MODULE) if gallery else target
            await self.failure_screenshots.failed(self.page, stage, before, target=target)

    def field(self, label):
        pattern = re.escape(label).replace(r"\(", r"\s*[（(]\s*").replace(r"\)", r"\s*[）)]")
        return self.page.locator(FIELD_SELECTOR).filter(has_text=re.compile(r"^\s*[*＊]?\s*" + pattern, re.I)).first

    def description(self):
        return self.page.frame_locator("iframe.cke_wysiwyg_frame:visible").first.locator("body[contenteditable=true]")

    async def verify_identity(self, shop, source):
        source_input = self.page.locator("input[name=sourceUrl]:visible")
        stage = "等待编辑页店铺名称"
        try:
            await self.field("店铺名称").get_by_text(shop, exact=True).first.wait_for(timeout=30000)
            stage = "等待编辑页来源链接"
            await source_input.wait_for(timeout=30000)
        except BrowserError as exc:
            evidence = await self.category_screenshot()
            raise PageResultUnknown(f"{stage}失败（{type(exc).__name__}），{evidence}") from exc
        if await source_input.input_value() != source:
            raise PageResultUnknown("编辑页的来源商品或店铺已变化")
        self.identity = (shop, source)

    async def choose(self, label, value, *, exact=False, decorated=False):
        field = self.field(label)
        if not await field.count():
            return False
        selector = field.locator(".ant-select-selector")
        if await selector.count() != 1:
            return False
        normalized = option_label(value)
        selected = await selector.locator(".ant-select-selection-item").all_inner_texts()
        if any(option_label(text) == normalized or (not exact and option_label(text).startswith(normalized + "("))
               for text in selected):
            return True
        await selector.click()
        match = re.compile(r"^\s*" + re.escape(value) + r"(?:\s*$|\s*[（(])", re.I)
        if exact:
            match = re.compile(r"^\s*" + re.escape(value) + r"\s*$", re.I)
        if decorated:
            match = re.compile(
                rf"^\s*{re.escape(value)}\s*[（(]AE存量[）)]\s*[*＊]+\s*[（(]{re.escape(value)}[）)]\s*$", re.I
            )
        choices = self.options.filter(has_text=match)
        with suppress(BrowserError):
            await choices.first.wait_for(timeout=1200)
        if not await choices.count():
            search = selector.locator("input[type=search]")
            if await search.count() == 1 and await search.is_editable():
                await search.fill(value)
                with suppress(BrowserError):
                    await choices.first.wait_for(timeout=1800)
        if exact and await choices.count() > 1:
            raise ListingIncomplete(ListingIssue(field=label, message=f"{value} 有多个同名选项，无法唯一选择"))
        if await choices.count() != 1:
            await self.page.keyboard.press("Escape")
            return False
        text = option_label(await choices.inner_text())
        if not decorated and text != normalized and not text.startswith(normalized + "("):
            await self.page.keyboard.press("Escape")
            return False
        await choices.click()
        await self.page.keyboard.press("Escape")
        return True

    def category_selection(self):
        return self.field("产品分类").locator(".ant-select-selection-item:visible")

    async def category_screenshot(self):
        try:
            root = getattr(self.failure_screenshots, "directory", None)
            if not root:
                return "未启用诊断截图"
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = root / f"category-{uuid4().hex[:16]}.png"
            image = await self.page.screenshot(timeout=4000, mask=[
                self.field("店铺名称"), self.page.locator("input[name=sourceUrl],input[type=password]"),
            ])
            with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
                file.write(image)
            return f"截图 {path.name}"
        except Exception as exc:
            return f"截图失败（{type(exc).__name__}）"

    async def category(self, *, refresh=False):
        with ForecastTrace(self.page) as trace:
            await self._select_category(trace, refresh)

    async def _select_category(self, trace, refresh):
        field = self.field("产品分类")
        title = self.field("产品标题").locator("input[type=text]")
        selected = self.category_selection()
        dialog = self.page.get_by_role("dialog").filter(
            visible=True, has=self.page.get_by_text("速卖通平台推荐分类", exact=True)
        )
        rows = dialog.locator(".ant-radio-wrapper:visible")
        recommendation = rows.filter(
            has_text=re.compile(r"(?:^|[>＞])\s*Sex\s+Products\s*(?:[（(]\s*成人用品\s*[）)])?\s*[>＞]", re.I)
        ).first
        start = monotonic()
        leaf = ""
        for attempt in range(1, 4):
            stage = "等待产品标题加载"
            try:
                await expect(title).not_to_have_value("", timeout=30000)
                if self.keep_category:
                    stage = "读取原待发布类目"
                    await selected.wait_for(state="visible", timeout=30000)
                    await expect(selected).to_have_text(re.compile(r"\S"), timeout=10000)
                    return
                stage = "等待产品分类控件及加载遮罩消失"
                await field.wait_for(timeout=15000)
                await self.page.locator("#dPageLoading:visible,.ant-spin-spinning:visible").first.wait_for(
                    state="hidden", timeout=15000
                )
                current = await selected.all_inner_texts()
                if current and current[0].strip() and not current[0].strip().startswith("请选择") and not refresh and not leaf:
                    return
                if leaf and current and category_pattern(leaf).fullmatch(current[0]):
                    return
                if not await dialog.count():
                    stage = "等待商品和分类请求结束、加载遮罩消失后稳定 1 秒"
                    await self.page.dxm_activity.settle(
                        self.page.locator("#dPageLoading:visible,.ant-spin-spinning:visible").first
                    )
                    stage = "点击自动识别分类"
                    await field.get_by_text("自动识别分类", exact=True).click(timeout=10000)
                stage = "等待速卖通平台推荐分类弹窗"
                async with asyncio.timeout(30):
                    await dialog.wait_for(timeout=30000)
                    stage = "等待推荐分类选项加载"
                    await rows.first.wait_for(timeout=30000)
                if not await recommendation.count():
                    stage = f"推荐列表共 {await rows.count()} 项，没有 Sex Products 路径"
                    raise ValueError("no_match")
                stage = "选择首条 Sex Products 推荐"
                leaf = re.split(r"[>＞]", await recommendation.inner_text())[-1].strip()
                if not leaf:
                    stage = "推荐路径缺少末级类目"
                    raise ValueError("no_leaf")
                await recommendation.click()
                await expect(recommendation.get_by_role("radio")).to_be_checked(timeout=4000)
                stage = "点击推荐分类确定按钮"
                await dialog.get_by_role("button", name=CONFIRM).click()
                stage = "等待推荐分类弹窗关闭"
                await dialog.wait_for(state="hidden", timeout=10000)
                stage = f"核对末级类目 {leaf[:55]} 回显"
                await expect(selected).to_have_text(category_pattern(leaf), timeout=15000)
                return
            except (AssertionError, BrowserError, TimeoutError, ValueError) as exc:
                detail = type(exc).__name__
                if isinstance(exc, ValueError):
                    detail = "无法匹配"
                elif "intercepts pointer events" in str(exc):
                    detail = "点击被遮挡"
                elif "strict mode violation" in str(exc):
                    detail = "匹配到多个控件"
                elif isinstance(exc, (TimeoutError, BrowserTimeout)):
                    detail = "等待超时"
                message = f"第 {attempt} 次失败，{stage}（{detail}），累计 {monotonic()-start:.1f} 秒"
                final = attempt == 3 or self.page.is_closed()
                reopen = (not final and not self.keep_category and self.identity and not leaf
                          and not isinstance(exc, ValueError) and not refresh)
                if not self.keep_category:
                    message += "，" + trace.status
                if final or reopen:
                    message += "，" + await self.category_screenshot()
                logging.getLogger(__name__).warning("dx category %s", message)
                if reopen:
                    await asyncio.sleep(attempt)
                    try:
                        original = self.page.url
                        await self.page.reload(wait_until="domcontentloaded", timeout=30000)
                        if self.page.url != original or urlsplit(original).path != EDIT_PATH:
                            raise PageResultUnknown("编辑页地址变化")
                        await self.verify_identity(*self.identity)
                    except (BrowserError, PageResultUnknown) as error:
                        reason = str(error) if isinstance(error, PageResultUnknown) else type(error).__name__
                        self.reload_error = f"分类重载或身份核验失败（{reason}），停止写入，" + await self.category_screenshot()
                        raise PageResultUnknown(self.reload_error) from error
                    trace.request = None
                    trace.status = "未观察到推荐请求"
                    continue
                with suppress(BrowserError):
                    if not self.keep_category and await dialog.count() == 1:
                        await dialog.get_by_role("button", name=re.compile(r"取\s*消")).click(timeout=2000)
                        await dialog.wait_for(state="hidden", timeout=2000)
                if final:
                    raise ListingIncomplete(ListingIssue(field="产品分类", message=message[:240])) from exc
                await asyncio.sleep(attempt)

    async def attempt(self, field, operation, *args, sku=None, **kwargs):
        target = self.field(field) if field in ("海关监管属性", "营销图片") and self.failure_screenshots else None
        before = await self.before_action(target=target)
        try:
            value = await operation(*args, **kwargs)
            if value is False:
                await self.failed_action(field, before, target=target)
                self.issues.append(ListingIssue(field=field, sku=sku, message="找不到与来源或配置一致的表单选项"))
            return value
        except ListingIncomplete as exc:
            self.issues.extend(exc.issues)
        except (BrowserError, PageResultUnknown, AssertionError):
            self.issues.append(ListingIssue(field=field, sku=sku, message="表单控件操作失败或未能确认结果"))
        except Exception:
            await self.failed_action(field, before, target=target)
            raise
        await self.failed_action(field, before, target=target)
        with suppress(BrowserError):
            await self.page.keyboard.press("Escape")
        return None

    async def choose_brand(self, label, *, allow_sync=False):
        for attempt in range(2):
            for name in ("GO", "NONE"):
                if await self.choose(label, name, exact=True):
                    return True
            if not allow_sync:
                raise ListingIncomplete(ListingIssue(field=label, message="未找到可选的完整品牌名 GO 或 NONE"))
            if not attempt:
                sync = self.field(label).get_by_text("同步品牌", exact=True)
                if await sync.count() != 1:
                    break
                await sync.click()
                with suppress(BrowserError):
                    await self.page.locator(".ant-message-notice:visible").filter(
                        has_text=re.compile("同步成功|同步完成")
                    ).first.wait_for(timeout=3000)
        for name in ("GO", "NONE"):
            if await self.choose(label, name, exact=True, decorated=True):
                return True
        raise ListingIncomplete(ListingIssue(field=label, message="未匹配到 GO 或 NONE，请核对同步品牌结果"))

    async def fill_power(self, power_supply):
        for label, value in (("是否带电", "是" if power_supply else "否"),
                             ("电源方式", power_supply or "无电源")):
            field = self.field(label)
            if label == "电源方式" and await self.field("是否带电").count():
                with suppress(BrowserError):
                    await field.wait_for(state="visible", timeout=1200)
            if await field.count():
                await self.attempt(label, self.choose, label, value)

    async def attribute_gaps(self):
        category = await self.category_selection().all_inner_texts()
        if len(category) != 1 or not category[0].strip() or category[0].strip().startswith("请选择"):
            return ["产品分类"], []
        missing, absent = [], []
        for label, _ in COMMON_ATTRIBUTES:
            field = self.field(label)
            if not await field.count():
                absent.append(label)
                continue
            texts = await field.locator(".ant-select-selection-item:visible").all_inner_texts()
            if not any(t.strip() and not t.strip().startswith("请选择") for t in texts):
                missing.append(label)
        return missing, absent

    async def dependent_forms(self, material):
        missing, absent = await self.attribute_gaps()
        if missing == ["产品分类"]:
            self.issues.append(ListingIssue(field="海关监管属性及合规信息", message="产品分类未回显，未操作关联表单"))
            return {}, {}
        # A category change can replace controls that were filled earlier.
        for label, value in COMMON_ATTRIBUTES:
            if label in missing:
                if value is None:
                    await self.attempt(label, self.choose_brand, label, allow_sync=True)
                else:
                    await self.attempt(label, self.choose, label, value)
        for attempt in range(21):
            missing, absent = await self.attribute_gaps()
            customs_ready = await self.field("海关监管属性").count()
            compliance_ready = any([await self.field(name).count() for name in COMPLIANCE])
            if not missing and not absent and customs_ready and compliance_ready:
                break
            if attempt < 20:
                await asyncio.sleep(0.25)
        if missing or absent:
            gaps = [*missing, *absent]
            self.issues.append(ListingIssue(field="海关监管属性及合规信息",
                                            message="前置项缺失或未回显：" + "、".join(gaps) + "，" + await self.category_screenshot()))
            return {}, {}
        reason = "分类及属性已回显，等待 5 秒后入口仍未出现"
        customs, compliance = {}, {}
        if customs_ready:
            customs = await self.attempt("海关监管属性", self.fill_customs, material)
        else:
            self.issues.append(ListingIssue(field="海关监管属性", message=reason))
        if compliance_ready or any([await self.field(name).count() for name in COMPLIANCE]):
            compliance = await self.attempt("合规信息", self.fill_compliance)
        else:
            self.issues.append(ListingIssue(field="合规信息", message=reason))
        return customs or {}, compliance or {}

    async def fill(self, listing):
        self.report_stage("填写产品分类")
        rule = listing.category_mapping if not self.keep_category or self.native_mapping else None
        if rule and not self.native_mapping:
            try:
                await select_path(self.page, rule)
                self.keep_category = True
            except (BrowserError, AssertionError) as exc:
                raise ListingIncomplete(ListingIssue(field="产品分类", message="配置路径未确认，未替换分类")) from exc
        await self.attempt("产品分类", self.category)
        if self.native_mapping and any(i.field == "产品分类" for i in self.issues):
            raise ListingIncomplete(*self.issues)
        if rule:
            try:
                await expect(self.category_selection()).to_contain_text(rule.path.split(">")[-1].strip())
            except (BrowserError, AssertionError) as exc:
                raise ListingIncomplete(ListingIssue(field="产品分类", message="映射后分类与配置不符")) from exc
        if self.reload_error:
            raise PageResultUnknown(self.reload_error)
        self.report_stage("填写标题和商品属性")
        if listing.title is not None:
            await self.attempt("产品标题", self.field("产品标题").locator("input[type=text]").fill, listing.title)
        if await self.category_selection().count():
            with suppress(BrowserError):
                await self.field("品牌(Brand Name)").wait_for(state="visible", timeout=5000)
        for label, value in (
            ("备货类型", "国内履约"), *COMMON_ATTRIBUTES,
            ("中国省份", "浙江"), ("适用年龄", "18+"),
        ):
            if await self.field(label).count():
                if label == "品牌(Brand Name)":
                    await self.attempt(label, self.choose_brand, label, allow_sync=True)
                else:
                    await self.attempt(label, self.choose, label, value)
        await self.attempt("带电及电源方式", self.fill_power, listing.power_supply)
        for label in ("材质", "面具材质"):
            if await self.field(label).count():
                if listing.material:
                    await self.attempt(label, self.choose_material, label, listing.material, listing.material_hint)
                else:
                    self.issues.append(ListingIssue(field=label, message="1688 未提供可确认的材质"))
        sku_images = {image.url: image for image in (*listing.images, *listing.sku_images)} if listing.localized_images else {}
        if listing.variants:
            self.report_stage("填写规格及库存")
            await self.attempt("自定义属性", self.clear_custom_attributes)
            if self.native_mapping or self.existing_pending:
                await self.fill_variants(listing.variants, listing.shipping_origin, sku_images)
            else:
                await self.attempt("规格", self.fill_variants, listing.variants, listing.shipping_origin, sku_images)
        self.report_stage("填写物流与详情图")
        await self.attempt("物流属性", self.bulk_logistics)
        if listing.description is not None or listing.localized_images:
            await self.attempt("PC端描述", self.fill_description, listing)
        self.report_stage("替换主图")
        if listing.localized_images and (listing.gallery_urls or listing.unavailable_urls):
            primary = await self.attempt("产品主图", self.prepare_gallery, listing)
        else:
            primary = await self.attempt("产品主图", self.fill_primary, listing.images)
        primary_url, white_url = primary or (None, None)
        if listing.localized_images and primary_url and not self.saved_images.get("marketing_only"):
            self.saved_images["primary"] = primary_url
        self.report_stage("核对营销图片")
        await self.attempt("营销图片", self.fill_marketing, white_url)
        self.report_stage("填写海关监管属性及合规信息")
        return await self.attempt("海关监管属性及合规信息", self.dependent_forms, listing.material) or ({}, {})

    async def choose_material(self, label, source, hint):
        values = dict.fromkeys(filter(None, (source, MATERIAL_ALIASES.get(source), hint)))
        for value in values:
            if await self.choose(label, value):
                return True
        return False

    async def upload_detail_image(self, image, number):
        """Use the PC editor uploader, accepting only a single new durable HTTPS link."""
        body = self.description()
        pictures = body.locator("img")
        read = "nodes => nodes.map(n => n.getAttribute('src'))"
        before = set(await pictures.evaluate_all(read))
        dialog = self.page.locator(".ant-modal:visible").filter(has_text="多图上传")
        failures = []

        async def added():
            return {src for src in await pictures.evaluate_all(read) if detail_link(src)} - before

        for attempt in (1, 2):
            stage = "检查延迟插入"
            try:
                if attempt == 2:
                    links = await added()
                    if len(links) == 1:
                        return links.pop()
                    if links:
                        failures.append("出现多个新增链接，无法确定对应图片")
                        break
                stage = "打开详情图片菜单"
                toolbar = self.page.locator(".cke_inner:visible").filter(
                    has=self.page.locator("iframe.cke_wysiwyg_frame:visible")
                ).first
                await toolbar.locator('[title="选择图片"]:visible').click(timeout=3500)
                panel = self.page.frame_locator("iframe.cke_panel_frame:visible")
                await panel.get_by_text("本地上传", exact=True).click(timeout=3500)
                stage = "选择加工文件"
                async with self.page.expect_file_chooser(timeout=5000) as chooser:
                    await dialog.get_by_text("选择图片", exact=True).click(timeout=3500)
                file = await chooser.value
                async with UploadTrace(self.failure_screenshots, self.page, dialog, f"详情图-{number}-尝试{attempt}") as trace:
                    stage = "等待上传回调"
                    await trace.shot("01-before")
                    async with self.page.expect_response(
                        lambda r: urlsplit(r.url).path.endswith("/cosDxmCallBack.json")
                        and r.request.method == "POST", timeout=20000,
                    ) as callback:
                        content = base64.b64decode(image.translated_jpeg, validate=True)
                        trace.log("choose_file", sha256=sha256(content).hexdigest(), size=len(content))
                        await file.set_files({
                            "name": f"detail-{number}.jpg", "mimeType": "image/jpeg",
                            "buffer": content,
                        })
                        trace.log("selected")
                        await trace.shot("02-selected")
                    response = await callback.value
                    stage = f"上传回调 HTTP {response.status}"
                    if not response.ok:
                        raise ValueError(stage)
                    payload = await response.json()
                    if not isinstance(payload, dict) or str(payload.get("code")) != "0":
                        stage = "上传回调业务未成功"
                        raise ValueError(stage)
                    stage = "等待上传预览"
                    await self.wait_detail_preview(dialog)
                    await trace.shot("preview")
                    stage = "确认详情图上传"
                    await dialog.get_by_role("button", name=CONFIRM).click(timeout=10000)
                    await dialog.wait_for(state="hidden", timeout=10000)
                    stage = "读取编辑器链接"
                    for _ in range(30):
                        links = await added()
                        if len(links) == 1:
                            trace.target = body
                            trace.log("inserted", image=image_id(next(iter(links))))
                            return links.pop()
                        if links:
                            failures.append("出现多个新增链接，无法确定对应图片")
                            trace.log("ambiguous")
                            trace.ambiguous = True
                            break
                        await asyncio.sleep(.3)
                    if links:
                        break
                    stage = "编辑器未新增 HTTPS 图片链接"
                    raise ValueError(stage)
            except (BrowserError, ValueError, TimeoutError) as exc:
                failures.append(f"第{attempt}次{stage}失败（{type(exc).__name__}）")
                try:
                    if await dialog.count() == 1:
                        await dialog.get_by_role("button", name=re.compile(r"取\s*消")).click(timeout=2000)
                        await dialog.wait_for(state="hidden", timeout=3000)
                    else:
                        await self.page.keyboard.press("Escape")
                except BrowserError:
                    failures.append("无法关闭上传弹窗")
                    break
        raise ListingIncomplete(ListingIssue(
            field="详情图", message=f"第 {number} 张{'，'.join(failures)}，使用原链接",
        ))

    @staticmethod
    async def wait_detail_preview(dialog):
        for _ in range(40):
            if await dialog.evaluate("""el => {
                const visible = n => n.getClientRects().length > 0;
                return Array.from(el.querySelectorAll('img')).some(n =>
                    visible(n) && n.complete && n.naturalWidth >= 48 && n.naturalHeight >= 48
                    && n.width >= 32 && n.height >= 32)
                    || Array.from(el.querySelectorAll('div,li')).some(n =>
                        visible(n) && n.clientWidth >= 48 && n.clientHeight >= 48
                        && /url\\(["']?(https:|blob:|data:image)/.test(getComputedStyle(n).backgroundImage));
            }"""):
                return
            await asyncio.sleep(.25)
        raise TimeoutError("missing detail preview")

    async def fill_description(self, listing):
        body = self.description()
        urls = []
        if listing.localized_images:
            saved = self.saved_images.get("variants", {})
            uploaded = {v.image: saved[v.sku_code] for v in listing.variants
                        if detail_link(saved.get(v.sku_code))}
            for number, image in enumerate(listing.images, 1):
                url = image.url
                if image.translated_jpeg:
                    if url not in uploaded:
                        try:
                            link = await self.upload_detail_image(image, number)
                        except ListingIncomplete as exc:
                            self.issues.extend(exc.issues)
                            link = None
                        uploaded[url] = link if detail_link(link) else url
                    url = uploaded[url]
                urls.append(url)
        if not urls and not getattr(listing, "unavailable_urls", None):
            urls = await body.locator("img").evaluate_all("images => images.map(img => img.src)")
        if not all(map(detail_link, urls)):
            self.issues.append(ListingIssue(field="详情图", message="跳过非 HTTPS 或无效图片链接"))
            urls = list(filter(detail_link, urls))
        if not urls:
            raise ListingIncomplete(ListingIssue(field="详情图", message="没有可写入的详情图片"))
        html = await body.evaluate("""(el, urls) => urls.map(url => {
            const img = el.ownerDocument.createElement('img');
            img.src = url;
            return '<p>' + img.outerHTML + '</p>';
        }).join('')""", urls)
        if len(html.encode("utf-16-le")) > 200000:
            raise ListingIncomplete(ListingIssue(field="PC端描述", message="图片链接合计超过 10 万字符"))
        await body.evaluate("""async (el, html) => {
            const win = el.ownerDocument.defaultView;
            const editor = Object.values(win.parent.CKEDITOR?.instances || {})
                .find(e => e.document?.$ === el.ownerDocument);
            if (editor) {
                await new Promise((resolve, reject) => {
                    const timer = setTimeout(() => reject(new Error('editor timeout')), 5000);
                    editor.setData(html, {callback() {clearTimeout(timer); resolve();}});
                });
                editor.updateElement();
                editor.fire('change');
            } else {
                el.innerHTML = html;
                el.dispatchEvent(new win.InputEvent('input', {bubbles: true}));
                el.dispatchEvent(new win.Event('change', {bubbles: true}));
            }
        }""", html)
        await body.press("Tab")
        self.saved_images["description"] = urls

    async def clear_custom_attributes(self):
        if not await self.page.get_by_placeholder("属性名 - 例如：Color", exact=True).count():
            return
        await self.field("自定义属性").get_by_text("批量操作", exact=False).filter(visible=True).click()
        await self.page.get_by_text("删除全部", exact=True).filter(visible=True).first.click()
        await self.page.get_by_role("dialog").filter(visible=True).get_by_role("button", name=CONFIRM).click()

    async def wait_variant_rows(self, expected, controls, *, choosing=False):
        deadline = monotonic() + 15
        while True:
            counts = {key: await control.count() for key, control in controls.items()}
            if choosing:
                ready = counts["可选规格"] >= expected
            else:
                ready = all(n == expected for n in counts.values())
            if ready:
                return
            if monotonic() >= deadline:
                stage = "等待变种控件" if choosing else "等待映射后规格行"
                actual = "、".join(f"{key} {n}" for key, n in counts.items())
                evidence = await self.category_screenshot()
                raise ListingIncomplete(ListingIssue(
                    field="变种", message=f"{stage}超时，预期 {expected}，实际{actual}，{evidence}"
                ))
            await asyncio.sleep(0.25)

    @staticmethod
    def match_name_rows(sku_keys, rows):
        positions = []
        for key in sku_keys:
            matches = [
                i for i, (color, value, _) in enumerate(rows)
                if key in (color, f"({value})", f"{color} ({value})")
            ]
            if len(matches) != 1 or matches[0] in positions:
                raise ListingIncomplete(ListingIssue(
                    field="变种名称", message=f"第 {len(positions) + 1} 个规格无法唯一对应名称框，匹配 {len(matches)} 个，未覆盖"
                ))
            positions.append(matches[0])
        return positions

    async def fill_variants(self, variants, shipping_origin, sku_images=None):
        swatches = self.page.locator(".sku-checkbox:visible")
        if len(variants) > 1 and not (self.native_mapping or self.existing_pending):
            await self.wait_variant_rows(len(variants), {"可选规格": swatches}, choosing=True)
        headings = self.page.get_by_text("供货价(CNY)", exact=True)
        if not await headings.count():
            raise ListingIncomplete(ListingIssue(field="供货价币种", message="需提供店铺币种的核算规则"))
        table = headings.first.locator("xpath=ancestor::table[1]")
        goods = self.page.get_by_text("重量（kg）", exact=True).first.locator("xpath=ancestor::table[1]")
        if not (self.native_mapping or self.existing_pending) and await swatches.count():
            if await swatches.count() < len(variants):
                raise ListingIncomplete(ListingIssue(field="变种", message="店小秘可选规格不足，请人工对应"))
            # 颜色作为规格显示槽。自定义英文规格名是实际买家区分项。
            candidates = await swatches.all()
            for index, swatch in enumerate(candidates):
                checked = await swatch.locator("..").locator("input[type=checkbox]").is_checked()
                if checked != (index < len(variants)):
                    await swatch.click()
        sku_rows = table.locator("tbody tr").filter(has=self.page.locator("input[name=variationSku]"))
        goods_rows = goods.locator("tbody tr").filter(has=self.page.locator("input[name=variationWeight]"))
        controls = {"编码行": sku_rows, "重量行": goods_rows}
        await self.wait_variant_rows(len(variants), controls)

        def row_keys(rows):
            return rows.evaluate_all("rs => rs.map(r => r.cells[1]?.innerText.trim() || '')")

        sku_keys, goods_keys = await row_keys(sku_rows), await row_keys(goods_rows)
        if len(variants) > 1 and (sku_keys != goods_keys or len(set(sku_keys)) != len(variants) or not all(sku_keys)):
            raise ListingIncomplete(ListingIssue(field="变种", message="无法确认供货价和包装资料属于同一规格"))
        candidates = self.page.locator("tr input[maxlength='20']:visible")
        name_rows = await candidates.evaluate_all("""inputs => inputs.map(input => [
            input.closest('tr')?.cells[0]?.innerText.trim() || '',
            input.value.trim(),
            input.closest('tr')?.querySelector('img')?.src || '',
        ])""")
        if len(variants) > 1:
            positions = self.match_name_rows(sku_keys, name_rows)
        else:
            positions = [0] if len(name_rows) == 1 else []
        names = [candidates.nth(i) for i in positions]
        saved_codes = await sku_rows.locator("input[name=variationSku]").evaluate_all("inputs => inputs.map(input => input.value)")
        variants_by_code = {variant.sku_code: variant for variant in variants}
        if len(saved_codes) == len(variants) and set(saved_codes) == set(variants_by_code):
            variants = [variants_by_code[code] for code in saved_codes]
        elif len(variants) > 1:
            keys = [name_rows[i][2] for i in positions]
            by_image = {image_key(v.image): v for v in variants if v.image}
            ordered = [image_key(url) for url in keys]
            if len(set(ordered)) == len(variants) and set(ordered) == set(by_image) and "" not in ordered:
                variants = [by_image[key] for key in ordered]
            elif self.native_mapping or self.existing_pending:
                values = [name_rows[i][1] for i in positions]
                original = {v.source_name: v for v in variants if v.source_name}
                if len(set(values)) != len(variants) or set(values) != set(original):
                    raise ListingIncomplete(ListingIssue(field="变种主题", message="映射后名称、图片无法唯一对应来源 SKU，未覆盖"))
                variants = [original[value] for value in values]
            elif any(key in by_image for key in ordered):
                raise ListingIncomplete(ListingIssue(field="规格", message="变种图片无法唯一对应 SKU，未按行号猜测"))
        self.package_codes = [v.sku_code for v in variants]
        stock_column = await self.attempt("库存列", self.stock_column, table)
        for index, variant in enumerate(variants):
            self.report_stage(f"填写第 {index+1}/{len(variants)} 个规格及库存")
            sku_row, good_row = sku_rows.nth(index), goods_rows.nth(index)
            await self.attempt("SKU 编码", sku_row.locator("input[name=variationSku]").fill,
                               variant.sku_code, sku=variant.sku_code)
            if variant.supply_price_cny is not None:
                await self.attempt("供货价", sku_row.locator("input[name=price]").fill,
                                   f"{variant.supply_price_cny:.2f}", sku=variant.sku_code)
            if variant.name and names:
                await self.attempt("规格名称", names[index].fill, variant.name.replace(" ", "-"), sku=variant.sku_code)
            if variant.omit_image:
                if names:
                    scope = names[index].locator("xpath=ancestor::tr[1]")
                    await self.attempt("移除失效规格图", self.clear_sku_photo, scope, sku=variant.sku_code)
                else:
                    self.issues.append(ListingIssue(field="规格图", sku=variant.sku_code, message="未定位失效规格图，需核对"))
            elif variant.image and sku_images and variant.image in sku_images:
                issue = ListingIssue(field="规格图", sku=variant.sku_code, message="未能在店小秘确认该规格的图片上传")
                image = sku_images.get(variant.image)
                if image and names:
                    parameter = names[index].locator("xpath=ancestor::tr[1]")
                    previews = await self.image_previews(parameter)
                    if not image.translated_jpeg and len(previews) == 1 and image_key(previews[0]) == image_key(image.url):
                        saved = previews[0]
                    elif not image.translated_jpeg and previews:
                        saved = None
                        self.issues.append(ListingIssue(field="规格图", sku=variant.sku_code, message="保留已有规格图，来源未匹配"))
                    else:
                        saved = await self.attempt("规格图", self.upload_sku_image, parameter, image, issue, sku=variant.sku_code)
                    if saved:
                        self.saved_images.setdefault("variants", {})[variant.sku_code] = saved
                    elif image.translated_jpeg:
                        self.saved_images.setdefault("unconfirmed", set()).add(variant.sku_code)
                else:
                    self.issues.append(issue)
            if variant.stock is None or not shipping_origin:
                self.issues.append(ListingIssue(field="仓库库存", sku=variant.sku_code, message="缺少可确认的库存或发货地"))
            elif stock_column is not None:
                warehouse = await self.attempt("仓库库存", self.fill_stock, sku_row.locator("td").nth(stock_column),
                                               variant, shipping_origin=shipping_origin, sku=variant.sku_code)
                if warehouse:
                    self.stock_warehouses[variant.sku_code] = warehouse
            package = variant.package
            if all(v is None for v in (package.length_cm, package.width_cm, package.height_cm)):
                self.empty_packages[variant.sku_code] = good_row
            for field, label, value in (
                ("variationWeight", "包装重量", variant.package.weight_kg),
                ("variationLength", "包装长", variant.package.length_cm),
                ("variationWidth", "包装宽", variant.package.width_cm),
                ("variationHeight", "包装高", variant.package.height_cm),
            ):
                if value is not None:
                    await self.attempt(label, good_row.locator(f"input[name={field}]").fill,
                                       f"{value:g}", sku=variant.sku_code)

    async def stock_column(self, table):
        headers = await table.locator("thead tr").last.locator("th").all_inner_texts()
        columns = [index for index, label in enumerate(headers) if label.strip().startswith("库存")]
        if len(columns) != 1:
            raise ListingIncomplete(ListingIssue(field="库存", message="无法唯一定位国内履约库存列"))
        return columns[0]

    async def stock_dialog(self, cell):
        await cell.locator(".icon_edit2.link:visible").click()
        dialog = self.page.locator(".edit-stock-modal:visible")
        await dialog.wait_for()
        return dialog

    def warehouse_input(self, dialog, warehouse):
        row = dialog.get_by_text(warehouse, exact=True).locator("xpath=ancestor::tr[1]")
        return row.get_by_placeholder("请输入", exact=True).filter(visible=True)

    async def fill_stock(self, cell, variant, *, shipping_origin=None, warehouse=None):
        issue = ListingIssue(field="库存", sku=variant.sku_code, message="未能确认店小秘库存输入或履约仓库")
        try:
            dialog = await self.stock_dialog(cell)
            labels = await dialog.locator("tbody tr").filter(
                has=self.page.get_by_placeholder("请输入", exact=True),
            ).locator("td:first-child").all_inner_texts()
            warehouse = warehouse or choose_jit_warehouse(shipping_origin, [label.strip() for label in labels])
            if not warehouse:
                raise ListingIncomplete(ListingIssue(field="履约仓库", sku=variant.sku_code,
                                                     message="无法根据 1688 发货地唯一匹配履约仓库"))
            quantity = self.warehouse_input(dialog, warehouse)
            await quantity.fill(str(variant.stock))
            await quantity.press("Tab")
            confirm = dialog.get_by_role("button", name=CONFIRM)
            await confirm.hover()
            current = self.page.get_by_text("应用到当前变种", exact=True).filter(visible=True)
            try:
                await current.click(timeout=1800)
            except BrowserError:
                # 有的店小秘版本点击确定后才打开应用范围菜单，单规格则直接确认。
                await confirm.click()
                if await dialog.is_visible():
                    await current.click(timeout=3500)
            await expect(dialog).not_to_be_visible(timeout=5000)
            if await self.stock_value(cell) != variant.stock:
                raise ListingIncomplete(issue)
        except (BrowserError, AssertionError) as exc:
            raise ListingIncomplete(issue) from exc
        return warehouse

    async def stock_value(self, cell):
        inputs = cell.locator("input:visible:not([type=checkbox])")
        value = await inputs.first.input_value() if await inputs.count() == 1 else await cell.inner_text()
        match = re.match(r"\s*([0-9]+)(?![0-9])(?:\s|$)", value)
        return int(match[1]) if match else None

    async def bulk_logistics(self):
        logistics = self.page.get_by_text("物流属性", exact=True).first.locator("xpath=ancestor::th[1]")
        await logistics.get_by_text(re.compile("批量")).click()
        dialog = self.page.get_by_role("dialog").filter(visible=True)
        await dialog.get_by_text("普货", exact=True).filter(visible=True).click()
        await dialog.get_by_text("全部SKU", exact=True).filter(visible=True).click()
        await dialog.get_by_role("button", name=CONFIRM).click()

    async def image_previews(self, scope):
        return await scope.locator("img:visible").evaluate_all("images => images.map(img => img.currentSrc || img.src)")

    async def wait_image(self, scope, expected, *, first=False):
        key = image_key(expected)
        for attempt in range(41):
            if attempt:
                await asyncio.sleep(0.25)
            previews = await self.image_previews(scope)
            if key and any(image_key(url) == key for url in (previews[:1] if first else previews)):
                return True
        return False

    @staticmethod
    async def matching_sku_preview(previews, image):
        """A repeated upload can leave the same URL. Only accept identical bytes."""
        if len(previews) != 1 or not getattr(image, "translated_jpeg", None):
            return None
        url = next(iter(previews))
        try:
            target = urlsplit(url)
            if (target.scheme != "https" or target.port not in (443, None)
                    or not (target.hostname or "").endswith(".dianxiaomi.com")
                    or target.username is not None):
                return None
            expected = base64.b64decode(image.translated_jpeg, validate=True)
            if not expected:
                return None
            async with asyncio.timeout(4), httpx.AsyncClient(trust_env=False) as client:
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        return None
                    offset = 0
                    async for chunk in response.aiter_bytes():
                        if chunk != expected[offset:offset + len(chunk)]:
                            return None
                        offset += len(chunk)
                    return url if offset == len(expected) else None
        except (ValueError, httpx.HTTPError, TimeoutError):
            return None

    async def upload_sku_image(self, scope, image, issue):
        failures = []
        original = set(await self.image_previews(scope))
        if match := await self.matching_sku_preview(original, image):
            return match
        for attempt in (1, 2):
            if attempt == 2:
                await asyncio.sleep(1)
                # A delayed preview belongs to the previous attempt. Never overwrite it.
                current = await self.image_previews(scope)
                if match := await self.matching_sku_preview(current, image):
                    return match
                previews = [url for url in current if url not in original]
                if previews:
                    if len(previews) == 1 and previews[0].startswith("https://"):
                        return previews[0]
                    failures.append("预览未稳定，跳过重复上传")
                    break
            network_errors = []

            def observe(response):
                url = urlsplit(response.url)
                host = url.hostname or ""
                if response.status < 400 or not (host == "dianxiaomi.com" or host.endswith(".dianxiaomi.com")):
                    return
                stage = {"getSign.json": "获取上传签名", "cosDxmCallBack.json": "确认上传回调"}.get(
                    url.path.rsplit("/", 1)[-1]
                )
                if response.request.method == "PUT" and host.endswith("-cos.dianxiaomi.com"):
                    stage = "上传图片文件"
                if stage:
                    network_errors.append(f"{stage}：HTTP {response.status}")

            self.page.on("response", observe)
            try:
                return await self.upload_image(scope, image, issue)
            except (ListingIncomplete, BrowserError) as exc:
                reason = exc.issues[0].message if isinstance(exc, ListingIncomplete) else "定位上传控件失败"
                if network_errors:
                    reason = network_errors[-1]
                failures.append(f"第{attempt}次：{reason}")
                logging.getLogger(__name__).warning("规格图 %s %s", issue.sku, failures[-1])
                with suppress(BrowserError):
                    await self.page.keyboard.press("Escape")
            finally:
                self.page.remove_listener("response", observe)
        raise ListingIncomplete(issue.model_copy(update={"message": "；".join(failures)[:240]}))

    async def repair_missing_images(self, listing, saved_images):
        images = {img.url: img for img in (*listing.images, *listing.sku_images)}
        if not any(v.image in images for v in listing.variants):
            return False
        rows, codes, _ = await self.ready_stock_grid(listing.variants)
        names = self.page.locator("tr input[maxlength='20']:visible")
        values = await names.evaluate_all("ns => ns.map(n => n.value)")
        saved = saved_images.setdefault("variants", {})
        repaired = False
        problems = []
        for v in listing.variants:
            if not v.image or v.image not in images:
                continue
            name = v.name.replace(" ", "-") if v.name else None
            issue = ListingIssue(field="规格图", sku=v.sku_code, message="无法唯一匹配规格，未补图")
            if (not name or codes.count(v.sku_code) != 1 or values.count(name) != 1
                    or sum(x.name.replace(" ", "-") == name for x in listing.variants if x.name) != 1):
                problems.append(issue)
                continue
            scope = names.nth(values.index(name)).locator("xpath=ancestor::tr[1]")
            try:
                if len(codes) > 1:
                    color = (await scope.locator("td").first.inner_text()).strip()
                    label = (await rows.nth(codes.index(v.sku_code)).locator("td").nth(1).inner_text()).strip()
                    if label not in (color, f"({name})", f"{color} ({name})"):
                        problems.append(issue)
                        continue
                await scope.scroll_into_view_if_needed()
                if await self.image_previews(scope):
                    continue
                await asyncio.sleep(1)
                if await self.image_previews(scope):
                    continue
                if await names.nth(values.index(name)).input_value() != name:
                    problems.append(issue)
                    continue
                saved[v.sku_code] = await self.upload_sku_image(scope, images[v.image], issue)
                repaired = True
            except ListingIncomplete as exc:
                problems.extend(exc.issues)
            except BrowserError:
                problems.append(issue.model_copy(update={"message": "补图时规格控件未就绪"}))
        if problems:
            saved_images["repair_issues"] = problems
        if repaired:
            try:
                await self.save("保存")
            except (BrowserError, PageResultUnknown):
                # Reopen once to check the actual persisted previews. Never repeat a save on timeout.
                logging.getLogger(__name__).warning("规格图补传保存响应不确定，回查原记录")
        return repaired

    async def upload_image(self, scope, image, issue):
        if issue.field == "主图库" and getattr(self, "_gallery_trace", None):
            return await self._upload_file(scope, image, issue, self._gallery_trace)
        label = "规格图-" + sha256(issue.sku.encode()).hexdigest()[:10] if issue.sku else "英文主图"
        async with UploadTrace(self.failure_screenshots, self.page, scope, label) as trace:
            return await self._upload_file(scope, image, issue, trace)

    async def _upload_file(self, scope, image, issue, trace):
        stage = "定位上传控件"

        def failure(reason):
            return ListingIncomplete(issue.model_copy(update={"message": stage + "：" + reason}))

        file_input = scope.locator('input[type="file"]')
        count = await file_input.count()
        use_menu = count == 0 and (issue.sku is not None or issue.field == "主图库")
        if count != 1 and not use_menu:
            raise failure("控件数量异常")
        before = set(await self.image_previews(scope))
        try:
            stage = "读取加工图"
            if image.translated_jpeg:
                content = base64.b64decode(image.translated_jpeg, validate=True)
                extension, mime = "jpg", "image/jpeg"
            else:
                stage = "下载原图"
                target = urlsplit(image.url)
                host = target.hostname or ""
                if (host != "alicdn.com" and not host.endswith(".alicdn.com")) or target.port not in (None, 443):
                    raise failure("来源地址不符合要求")
                async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
                    async with client.stream("GET", image.url) as response:
                        response.raise_for_status()
                        mime = response.headers.get("content-type", "").split(";")[0]
                        extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(mime)
                        if not extension:
                            raise failure("不支持的图片类型")
                        content = bytearray()
                        async for chunk in response.aiter_bytes():
                            content.extend(chunk)
                            if len(content) > 5_000_000:
                                raise failure("图片超过 5 MB")
            if issue.field == "主图库" and not image.translated_jpeg:
                self.original_upload_hashes[image.url] = sha256(content).digest()
            filename = f"listing-{sha256(content).hexdigest()[:16]}.{extension}"
            payload = {"name": filename, "mimeType": mime, "buffer": bytes(content)}
            await trace.shot("01-before")
            trace.log("file", sha256=sha256(content).hexdigest(), size=len(content))
            if use_menu:
                stage = "打开选择图片菜单"
                await scope.get_by_text("选择图片", exact=True).hover(timeout=3500)
                stage = "打开本地图片选择器"
                async with self.page.expect_file_chooser(timeout=5000) as chooser:
                    menu = self.page.locator(".ant-dropdown:visible:not(.ant-dropdown-hidden)")
                    local = menu.get_by_text("本地图片", exact=True).filter(visible=True)
                    await expect(local).to_have_count(1, timeout=3000)
                    await local.click(timeout=3500)
                picker = await chooser.value
                stage = "提交文件"
                trace.log("choose_file")
                await picker.set_files(payload)
            else:
                stage = "提交文件"
                trace.log("choose_file")
                await file_input.set_input_files(payload)
            trace.log("selected")
            await trace.shot("02-selected")
            stage = "等待店小秘上传预览"
            for poll in range(30):
                if poll == 6:
                    await trace.shot("waiting-preview")
                if issue.field == "主图库":
                    await self.expand_gallery(scope)
                added = [url for url in await self.image_previews(scope) if url.startswith("https://") and url not in before]
                if len(added) == 1:
                    trace.log("preview", image=image_id(added[0]))
                    return added[0]
                await asyncio.sleep(0.3)
        except AssertionError as exc:
            raise failure("未找到唯一可见的本地图片菜单") from exc
        except (BrowserError, ValueError, httpx.HTTPError) as exc:
            if isinstance(exc, BrowserError) and "strict mode violation" in str(exc):
                raise failure("多个可见控件同时匹配") from exc
            reason = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            raise failure(reason) from exc
        raise failure("9 秒内未出现唯一新图片")

    async def clear_sku_photo(self, scope):
        controls = scope.locator(".image-box .single-image .icon_delete")
        if await controls.count():
            await controls.click(timeout=3500)
            await expect(controls).to_have_count(0, timeout=4000)

    @staticmethod
    async def selected_gallery(cards):
        return await cards.evaluate_all(
            """els => els.filter(e => e.querySelector('input[type=checkbox]')?.checked !== false)
                         .map(e => e.querySelector('img')?.src || '')"""
        )

    @staticmethod
    async def set_gallery_card(cards, index, enabled, count):
        card = cards.nth(index)
        checkbox = card.locator("input[type=checkbox]")
        if await checkbox.count():
            if await checkbox.is_checked() != enabled:
                await card.get_by_text("选用", exact=True).click(timeout=4000)
                await expect(checkbox).to_be_checked(checked=enabled, timeout=4000)
        elif not enabled:
            await card.locator(".icon_delete").click(timeout=4000)
            await expect(cards).to_have_count(count-1, timeout=4500)

    async def drop_unavailable_gallery(self, cards, rejected):
        if not rejected:
            return
        # Re-read positions after each change: selecting or deleting a card can redraw the list.
        for _ in range(7):
            entries = await cards.evaluate_all("""els => els.map(e => [
                e.querySelector('img')?.src || '',
                e.querySelector('input[type=checkbox]')?.checked !== false
            ])""")
            invalid = next((index for index, (url, selected) in enumerate(entries)
                            if selected and image_key(url) in rejected), None)
            if invalid is None:
                return
            await self.set_gallery_card(cards, invalid, False, len(entries))
        if any(image_key(url) in rejected for url in await self.selected_gallery(cards)):
            raise ListingIncomplete(ListingIssue(field="主图库", message="失效原图仍被选用，未保存"))

    async def expand_gallery(self, module=None):
        if module is None:
            module = self.page.locator(GALLERY_MODULE)
        issue = ListingIssue(field="主图库", message="未确认完整图库，暂停替换或回查")
        try:
            if await module.count() != 1:
                raise ListingIncomplete(issue)
            expand = module.get_by_text("查看更多", exact=True).filter(visible=True)
            count = await expand.count()
            if count > 1:
                raise ListingIncomplete(issue)
            if count == 1:
                await expand.click(timeout=4000)
                await expand.wait_for(state="hidden", timeout=4000)
        except BrowserError as exc:
            raise ListingIncomplete(issue) from exc
        return module.locator(GALLERY_CARDS)

    async def wait_for_gallery_readback(self):
        """Wait for a stable, expanded gallery before comparing or repairing saved images."""
        module = self.page.locator(GALLERY_MODULE)
        loading = self.page.locator(EDITOR_LOADING)
        previous = None
        try:
            async with asyncio.timeout(15):
                while True:
                    await module.locator(GALLERY_CARDS).first.locator("img").wait_for(timeout=12000)
                    await loading.first.wait_for(state="hidden", timeout=12000)
                    cards = await self.expand_gallery(module)
                    current = await cards.evaluate_all("els => els.map(e => e.querySelector('img')?.src || '')")
                    if current and current == previous and not await loading.count():
                        return cards
                    previous = current if current and all(
                        urlsplit(url).scheme in ("http", "https") and image_key(url) for url in current
                    ) else None
                    await asyncio.sleep(.3)
        except (BrowserTimeout, TimeoutError) as exc:
            raise PageResultUnknown("已找到待发布记录，编辑页图库仍在加载，暂未核实主图") from exc

    async def gallery_match(self, url, image, cache):
        """Cache successful downloads only. Missing bytes do not establish a mismatch."""
        target = urlsplit(url)
        if (target.scheme != "https" or target.port not in (443, None) or target.username is not None
                or not (target.hostname or "").endswith(".dianxiaomi.com")):
            return False
        if url not in cache:
            failure = self.gallery_read_failures.get(url)
            if failure and monotonic() < failure[1]:
                return None
            status = None
            try:
                response = await self.page.request.get(url, timeout=4000, max_redirects=0)
                try:
                    if response.ok:
                        cache[url] = await response.body()
                    else:
                        status = response.status
                finally:
                    await response.dispose()
            except BrowserError:
                pass
            if url not in cache:
                # Recheck later, but avoid multiplying one failing request by every desired image.
                self.gallery_read_failures[url] = (status, monotonic() + 8)
                return None
            self.gallery_read_failures.pop(url, None)
        if not image.translated_jpeg:
            return sha256(cache[url]).digest() == self.original_upload_hashes.get(image.url)
        return cache[url] == base64.b64decode(image.translated_jpeg, validate=True)

    async def upload_gallery_once(self, module, cards, image, issue, cache):
        label = f"主图库-{self._gallery_number}"
        async with UploadTrace(self.failure_screenshots, self.page, module, label) as trace:
            self._gallery_trace = trace
            try:
                url = await self._confirm_upload(module, cards, image, issue, cache)
                trace.log("verified", image=image_id(url))
                return url
            finally:
                self._gallery_trace = None

    async def _confirm_upload(self, module, cards, image, issue, cache):
        self.saved_images.setdefault("gallery_uploads", set()).add(image.url)
        events = []

        def observe(response):
            path = urlsplit(response.url).path
            stage = {"getSign.json": "签名", "cosDxmCallBack.json": "回调"}.get(path.rsplit("/", 1)[-1])
            if response.request.method == "PUT":
                stage = "文件上传"
            if stage:
                events.append(f"{stage} HTTP {response.status}")

        self.page.on("response", observe)
        try:
            before = set(await cards.evaluate_all("els => els.map(e => e.querySelector('img')?.src || '')"))
            try:
                await self.upload_image(module, image, issue)
            except ListingIncomplete as exc:
                await self._gallery_trace.shot("preview-error")
                events.append(exc.issues[0].message or "上传未确认")
            # A timeout may still leave an uploaded file. Never resend an ambiguous submission.
            deadline = monotonic() + 12
            while True:
                await self.expand_gallery(module)
                current = await cards.evaluate_all("els => els.map(e => e.querySelector('img')?.src || '')")
                for url in set(current) - before:
                    if await self.gallery_match(url, image, cache):
                        return url
                if monotonic() >= deadline:
                    detail = "，".join(events[-4:]) or "未观察到上传响应"
                    raise ListingIncomplete(issue.model_copy(update={
                        "message": f"未确认加工图，不重复上传。{detail}"[:240]
                    }))
                await asyncio.sleep(.35)
        finally:
            self.page.remove_listener("response", observe)
            if self._gallery_trace.folder:
                logging.getLogger(__name__).info("主图库上传核实 %s", "，".join(events) or "未观察到上传响应")

    async def prepare_gallery(self, listing):
        try:
            async with asyncio.timeout(75):
                return await self.sync_gallery(listing)
        except TimeoutError as exc:
            raise ListingIncomplete(ListingIssue(field="主图库", message="主图处理超过 75 秒，转入保存前的只读核对")) from exc

    async def wait_for_late_gallery_previews(self, images, cache):
        """Give submitted files a final window to appear without uploading them again."""
        pending = list(images)
        try:
            async with asyncio.timeout(20):
                while pending:
                    cards = await self.expand_gallery()
                    urls = dict.fromkeys(await cards.evaluate_all(
                        "els => els.map(e => e.querySelector('img')?.src || '')"
                    ))
                    for image in pending[:]:
                        for url in urls:
                            if await self.gallery_match(url, image, cache):
                                pending.remove(image)
                                break
                    if pending:
                        await asyncio.sleep(0.75)
        except TimeoutError:
            return False
        return True

    async def require_gallery_replacement(self, listing):
        if listing.gallery_translation_failed:
            raise ListingIncomplete(ListingIssue(field="主图库", message="主图加工未完成，未保存"))
        if not listing.localized_images or not listing.gallery_urls:
            return
        source_urls = set(listing.gallery_urls)
        images = [image for image in listing.images if image.url in source_urls]
        failed = {image.url for image in images if image.fallback and not image.translated_jpeg}
        if failed:
            positions = "、".join(str(index) for index, url in enumerate(listing.gallery_urls, 1) if url in failed)
            raise ListingIncomplete(ListingIssue(field="主图库", message=f"第 {positions} 张未生成英文图，未保存"))
        if not any(image.translated_jpeg for image in images):
            return

        if not self.saved_images.get("verified_gallery"):
            # Reconcile previews that appeared while the other form fields were being processed.
            # This pass never uploads a file or switches to the fallback primary-image path.
            earlier = [issue for issue in self.issues if issue.field not in ("主图库", "产品主图")]
            upload_details = [issue for issue in self.issues if issue.field == "主图库"
                              and "未确认加工图" in (issue.message or "")]
            self.saved_images.pop("translated_primary", None)
            attempted = self.saved_images.get("gallery_uploads", set())
            missing = {listing.gallery_urls[i - 1] for i in self.saved_images.get("gallery_unconfirmed", [])}
            waiting = [image for image in images if image.url in attempted and image.url in missing
                       and image.translated_jpeg]
            cache = self.gallery_cache
            wait_expired = False
            try:
                if waiting:
                    wait_expired = not await self.wait_for_late_gallery_previews(waiting, cache)
                async with asyncio.timeout(35):
                    _, white = await self.sync_gallery(listing, allow_upload=False, cache=cache)
            except (ListingIncomplete, BrowserError, TimeoutError) as exc:
                message = "英文主图替换无法核实，未保存"
                if isinstance(exc, ListingIncomplete) and exc.issues:
                    message = f"{exc.issues[0].message}，未保存"
                elif isinstance(exc, TimeoutError):
                    message = "主图只读核对超过 35 秒，未保存"
                raise ListingIncomplete(ListingIssue(field="主图库", message=message), *upload_details) from exc
            if not self.saved_images.get("verified_gallery"):
                positions = "、".join(map(str, self.saved_images.get("gallery_unconfirmed", [])))
                reason = (f"第 {positions} 张英文主图未确认替换" if positions else
                          self.saved_images.get("gallery_mismatch") or "主图数量或顺序与替换计划不一致")
                if wait_expired and positions:
                    reason += "，额外等待 20 秒后仍未确认预览"
                raise ListingIncomplete(ListingIssue(field="主图库", message=f"{reason}，未保存"), *upload_details)
            self.issues[:] = earlier
            await self.attempt("营销图片", self.fill_marketing, white)

        self.saved_images["gallery_guard"] = True
        await self.check_gallery_before_save()

    async def check_gallery_before_save(self, *, readback=False):
        rejected = self.saved_images.get("gallery_rejected", ())
        guard = self.saved_images.get("gallery_guard")
        if not guard and (readback or not rejected):
            return
        expected = self.saved_images.get("verified_gallery")
        if readback:
            cards = await self.wait_for_gallery_readback()
            expected_keys = list(map(image_key, expected or ()))
            for attempt in range(10):
                actual = await self.selected_gallery(cards)
                if expected and (actual == expected or (
                    all(expected_keys) and len(set(expected_keys)) == len(expected_keys)
                    and list(map(image_key, actual)) == expected_keys
                )):
                    await UploadTrace(self.failure_screenshots, self.page, self.page.locator(GALLERY_MODULE),
                                      "保存后图库").gallery(cards, expected)
                    return
                if attempt < 9:
                    await asyncio.sleep(.3)
            raise ListingIncomplete(ListingIssue(
                field="主图库", message=f"已找到待发布记录，主图回查与保存计划不一致（预期 {len(expected or [])} 张，回查 {len(actual)} 张）",
            ))
        cards = await self.expand_gallery()
        await self.drop_unavailable_gallery(cards, rejected)
        if not guard:
            return
        actual = await self.selected_gallery(cards)
        if not expected or actual != expected:
            detail = self.gallery_mismatch(expected or (), actual)
            raise ListingIncomplete(ListingIssue(field="主图库", message=f"保存前主图发生变化，{detail}，未保存"))

    @staticmethod
    def gallery_mismatch(expected, actual, *, total=None):
        slots = [str(expected.index(url) + 1) if url in expected else "额外图" for url in actual]
        differences = [str(index + 1) for index in range(max(len(expected), len(actual)))
                       if expected[index:index+1] != actual[index:index+1]]
        detail = f"计划 {len(expected) if total is None else total} 张，页面选用 {len(actual)} 张"
        if slots:
            detail += "，当前顺序：" + "、".join(slots)
        if differences:
            detail += "，差异位置：" + "、".join(differences)
        return detail[:190]

    async def reconcile_saved_gallery(self, listing, saved_images):
        """Recover files that only became visible after saving, without submitting another upload."""
        cards = await self.wait_for_gallery_readback()
        urls = list(dict.fromkeys(await cards.evaluate_all(
            "els => els.map(e => e.querySelector('img')?.src || '')"
        )))
        cache = {}
        translated = {image.url: image for image in listing.images
                      if image.translated_jpeg and image.url in listing.gallery_urls}
        if not translated:
            return False
        for original, image in translated.items():
            if not any([await self.gallery_match(url, image, cache) for url in urls]):
                return False
        self.existing_pending = True
        for key in ("ordered_gallery", "gallery_original_copies"):
            if key in saved_images:
                self.saved_images[key] = saved_images[key]
        first, white = await self.sync_gallery(listing, allow_upload=False, cache=cache)
        if self.issues or not first or not self.saved_images.get("verified_gallery"):
            raise ListingIncomplete(*self.issues, ListingIssue(field="主图库", message="回查未确认正确的英文主图顺序"))
        self.saved_images["gallery_guard"] = True
        await self.fill_marketing(white)
        saved_images.update(self.saved_images)
        saved_images.pop("gallery_unconfirmed", None)
        try:
            await self.save("保存")
        except (BrowserError, PageResultUnknown):
            logging.getLogger(__name__).warning("主图替换保存响应不确定，回查原记录")
        return True

    async def identify_broken_gallery_source(self, listing, current, *, cache):
        """Infer one dead slot only when every other card proves the same saved order."""
        originals = listing.gallery_urls
        if len(current) < 2 or len(current) != len(originals) or len(set(current)) != len(current):
            return {}
        images = {image.url: image for image in listing.images}
        broken = {}
        for original, url in zip(originals, current, strict=True):
            image = images.get(original)
            if not image or not image.translated_jpeg:
                if image_key(original) != image_key(url):
                    return {}
                continue
            if await self.gallery_match(url, image, cache):
                continue
            previous = getattr(image, "previous_image_sha256", None)
            if previous and url in cache and sha256(cache[url]).hexdigest() == previous:
                continue
            status = self.gallery_read_failures.get(url, (None, 0))[0]
            if status not in (404, 410) or broken:
                return {}
            broken[original] = url
        return broken

    async def sync_gallery(self, listing, *, allow_upload=True, cache=None):
        module = self.page.locator(GALLERY_MODULE)
        if not listing.gallery_urls and not listing.unavailable_urls:
            if not allow_upload:
                raise ListingIncomplete(ListingIssue(field="主图库", message="回查时未找到唯一图库"))
            return await self.fill_primary(listing.images)
        cards = await self.expand_gallery(module)
        rejected = {image_key(url) for url in listing.unavailable_urls} - {""}
        self.saved_images["gallery_rejected"] = sorted(rejected)
        images = {img.url: img for img in listing.images}
        cache = self.gallery_cache if cache is None else cache

        async def sources():
            await self.expand_gallery(module)
            return await cards.evaluate_all("els => els.map(e => e.querySelector('img')?.src || '')")

        async def select(url, enabled, *, duplicate=False):
            urls = await sources()
            if url not in urls or (not duplicate and urls.count(url) != 1):
                raise ListingIncomplete(ListingIssue(field="主图库", message="无法唯一定位主图"))
            index = len(urls) - 1 - urls[::-1].index(url)
            await self.set_gallery_card(cards, index, enabled, len(urls))

        await self.drop_unavailable_gallery(cards, rejected)

        if allow_upload and self.existing_pending:
            current = list(dict.fromkeys(await sources()))
            keys = {image_key(url) for url in current}
            replaceable = {img.previous_image_sha256: img for img in images.values()
                           if getattr(img, "previous_image_sha256", None) and img.translated_jpeg
                           and image_key(img.url) in keys}
            if replaceable and len(await self.selected_gallery(cards)) >= 6:
                sample = next(iter(replaceable.values()))
                for url in current:
                    await self.gallery_match(url, sample, cache)
                for url in current:
                    if url in cache and sha256(cache[url]).hexdigest() in replaceable:
                        await select(url, False)

        if allow_upload and self.existing_pending:
            broken = await self.identify_broken_gallery_source(listing, await sources(), cache=cache)
        else:
            broken = {}

        # 新采集箱有选用开关。混排时原图留在前面会挤掉英文首图的顺位。
        originals = listing.gallery_urls
        ordered = self.saved_images.get("ordered_gallery", False)
        if (allow_upload and not self.existing_pending and 1 < len(originals) <= 6
                and any(getattr(images.get(u), "translated_jpeg", None) for u in originals)
                and not self.saved_images.get("gallery_uploads")):
            current = await sources()
            selected = await self.selected_gallery(cards)
            if (len(set(selected)) == len(selected) and selected
                    and all(current.count(u) == 1 for u in selected)
                    and all(sum(image_key(u) == image_key(v) for v in current) == 1 for u in originals)
                    and await cards.locator("input[type=checkbox]").count() == len(current)):
                ordered = self.saved_images["ordered_gallery"] = True
                for url in selected:
                    await select(url, False)

        planned = []
        replacements = {}
        late = []
        used = set()
        for number, original in enumerate(listing.gallery_urls, 1):
            self.report_stage(f"核对第 {number}/{len(listing.gallery_urls)} 张主图")
            urls = await sources()
            source = next((u for u in urls if image_key(u) == image_key(original)), None) or broken.get(original)
            img = images.get(original)
            issue = ListingIssue(field="主图库", message=f"第 {number} 张主图未确认")
            before = await self.before_action(gallery=True)
            try:
                if not img or not img.translated_jpeg:
                    if not source and not ordered:
                        raise ListingIncomplete(issue)
                    if ordered:
                        # 未加工图同样按序提交并按文件内容核对，二次核对只读已上传的卡片。
                        copies = self.saved_images.setdefault("gallery_original_copies", {})
                        if original not in copies:
                            if not allow_upload or original in self.saved_images.get("gallery_uploads", ()):
                                raise ListingIncomplete(issue)
                            self._gallery_number = number
                            copies[original] = await self.upload_gallery_once(
                                module, cards, img or ListingImage(url=original), issue, cache)
                        source = copies[original]
                    await select(source, True)
                    planned.append(source)
                    continue
                matches = []
                uncertain = False
                for url in urls:
                    if url == source or url in used:
                        continue
                    match = await self.gallery_match(url, img, cache)
                    if match:
                        matches.append(url)
                    elif match is None and url not in broken.values():
                        uncertain = True
                previous_digest = getattr(img, "previous_image_sha256", None) if self.existing_pending else None
                previous = [url for url in dict.fromkeys(urls) if url in cache
                            and previous_digest and sha256(cache[url]).hexdigest() == previous_digest]
                # Only withdraw verified stale copies when the original can still be identified.
                if source and not matches and previous and allow_upload:
                    for old in previous:
                        await select(old, False)
                    previous = []
                if previous_digest and not source and not matches and len(previous) != 1:
                    raise ListingIncomplete(ListingIssue(field="主图库", message="无法唯一核实待替换的旧加工图"))
                if not source and len(previous) == 1:
                    source = previous[0]
                if matches:
                    uploaded = matches[0]
                    for duplicate in reversed(matches[1:]):
                        await select(duplicate, False, duplicate=True)
                elif uncertain:
                    statuses = sorted({status for url in urls
                                       if (status := self.gallery_read_failures.get(url, (None, 0))[0]) is not None})
                    note = "（" + "、".join(f"HTTP {status}" for status in statuses) + "）" if statuses else ""
                    raise ListingIncomplete(ListingIssue(
                        field="主图库", message=f"无法核实既有加工图{note}，暂停重复上传",
                    ))
                elif source and allow_upload:
                    if original in self.saved_images.get("gallery_uploads", ()):
                        raise ListingIncomplete(ListingIssue(field="主图库", message="已提交上传，等待回查，不重复上传"))
                    # Dianxiaomi limits selected images. Pending editors without a checkbox
                    # require removing the card locally. The save guard preserves the saved record
                    # if the replacement fails.
                    await select(source, False)
                    if len(await self.selected_gallery(cards)) >= 6:
                        raise ListingIncomplete(ListingIssue(field="主图库", message="已选主图仍满 6 张，未上传"))
                    self._gallery_number = number
                    uploaded = await self.upload_gallery_once(module, cards, img, issue, cache)
                else:
                    raise ListingIncomplete(issue)
                if uploaded not in await sources():
                    raise ListingIncomplete(issue)
                if source and source != uploaded and source in await sources():
                    await select(source, False)
                for old in previous:
                    if old not in (source, uploaded):
                        await select(old, False)
                await select(uploaded, True)
                used.add(uploaded)
                replacements[original] = uploaded
                planned.append(uploaded)
            except (ListingIncomplete, BrowserError) as exc:
                await self.failed_action(f"主图库-{number}", before, gallery=True)
                reason = exc.issues[0].message if isinstance(exc, ListingIncomplete) else type(exc).__name__
                failure = ListingIssue(field="主图库", message=f"第 {number} 张：{reason}"[:240])
                self.issues.append(failure)
                if ordered and not (img and img.translated_jpeg):
                    continue
                if source:
                    if img and img.translated_jpeg:
                        late.append((original, source, img, len(planned), failure))
                    planned.append(source)

        # A card can arrive after its upload preview timed out, while another image was handled.
        # Reconcile every such card against the prepared bytes before deselecting the original.
        for original, source, image, index, failure in late:
            matches = [url for url in dict.fromkeys(await sources()) if url != source and url not in used
                       and await self.gallery_match(url, image, cache)]
            if not matches:
                continue
            uploaded, *duplicates = matches
            if source in await sources():
                await select(source, False)
            await select(uploaded, True)
            for duplicate in duplicates:
                await select(duplicate, False, duplicate=True)
            used.add(uploaded)
            replacements[original] = uploaded
            planned[index] = uploaded
            self.issues.remove(failure)

        # Moving an earlier card to the right uses the right half of the destination.
        # Verify actual order after each drag because the UI can accept a drag without moving a card.
        await self.drop_unavailable_gallery(cards, rejected)
        for index, expected in enumerate(() if ordered else planned):
            for _ in range(len(planned)):
                selected = await self.selected_gallery(cards)
                if index >= len(selected) or expected not in selected:
                    self.issues.append(ListingIssue(field="主图库", message=f"第 {index+1} 张未选用"))
                    break
                displaced = selected[index]
                if displaced == expected:
                    break
                urls = await sources()
                try:
                    if displaced in planned and planned.index(displaced) > index:
                        origin, destination = displaced, selected[planned.index(displaced)]
                        offset = 95
                    else:
                        origin, destination = expected, displaced
                        offset = 5
                    await cards.nth(urls.index(origin)).drag_to(
                        cards.nth(urls.index(destination)), target_position={"x": offset, "y": 40}, timeout=4000
                    )
                    if await self.selected_gallery(cards) == selected:
                        break
                except (BrowserError, ValueError, IndexError):
                    break
        await self.drop_unavailable_gallery(cards, rejected)
        urls = await self.selected_gallery(cards)
        await UploadTrace(self.failure_screenshots, self.page, module, "图库排序结果").gallery(cards, planned)
        if urls != planned or len(planned) != len(listing.gallery_urls):
            detail = self.gallery_mismatch(planned, urls, total=len(listing.gallery_urls))
            self.saved_images["gallery_mismatch"] = detail
            self.issues.append(ListingIssue(field="主图库", message=detail))
        else:
            self.saved_images.pop("gallery_mismatch", None)
        self.saved_images["gallery"] = urls
        unconfirmed = [index for index, url in enumerate(listing.gallery_urls, 1)
                       if getattr(images.get(url), "translated_jpeg", None) and url not in replacements]
        if unconfirmed:
            self.saved_images["gallery_unconfirmed"] = unconfirmed
        else:
            self.saved_images.pop("gallery_unconfirmed", None)
        if not unconfirmed and urls == planned and len(planned) == len(listing.gallery_urls):
            self.saved_images["verified_gallery"] = urls
            self.saved_images.pop("gallery_recheck", None)
        else:
            self.saved_images.pop("verified_gallery", None)
            if allow_upload:
                self.saved_images["gallery_recheck"] = True
        self.saved_images.pop("translated_primary", None)
        if (urls and self.saved_images.get("verified_gallery")
                and urls[0] == replacements.get(listing.gallery_urls[0])):
            self.saved_images["translated_primary"] = urls[0]
        white = next((img.url for img in listing.images if img.white_background and not img.translated_jpeg
                      and img.url in listing.gallery_urls), None)
        if not urls:
            raise ListingIncomplete(ListingIssue(field="主图库", message="尚未确认可选用的主图"))
        return urls[0], white

    async def fill_primary(self, images):
        field = self.field("产品图片")
        inputs = field.locator("input[type=checkbox]")
        labels = field.get_by_text("选用", exact=True).filter(visible=True)
        urls = await inputs.evaluate_all("""inputs => inputs.map(input => {
          for (let node = input.parentElement; node; node = node.parentElement) {
            if (node.querySelectorAll('input[type=checkbox]').length > 1) return '';
            const image = node.querySelector('img');
            if (image) return image.currentSrc || image.src;
          }
          return '';
        })""")
        saved = [] if urls else await field.locator("img:visible").evaluate_all(
            "images => images.map(img => img.currentSrc || img.src)"
        )
        for white in (True, False):
            candidates = [img for img in images if img.white_background != img.black_background
                          and img.white_background == white]
            originals = {image_key(img.url): img.url for img in candidates if not img.translated_jpeg}
            originals.pop("", None)
            for index, url in enumerate(urls or saved):
                original = originals.get(image_key(url))
                if not original:
                    continue
                if not urls and index:
                    if not white:
                        continue
                    first_black = next((img for img in images if img.black_background and not img.white_background
                                        and not img.translated_jpeg and image_key(img.url)
                                        and image_key(img.url) == image_key(saved[0])), None)
                    if first_black:
                        return first_black.url, original
                    self.saved_images["marketing_only"] = True
                if urls:
                    if len(urls) != await labels.count():
                        raise ListingIncomplete(ListingIssue(field="产品主图", message="图片与选用控件数量不一致"))
                    for i, checkbox in enumerate(await inputs.all()):
                        if await checkbox.is_checked() != (i == index):
                            await labels.nth(i).click()
                return original, original if white else None
            translated = next((img for img in candidates if img.translated_jpeg), None)
            if translated:
                issue = ListingIssue(field="英文主图", message="未能在店小秘确认英文图片上传并设为首图")
                if urls and len(urls) != await labels.count():
                    raise ListingIncomplete(issue)
                for i, checkbox in enumerate(await inputs.all()):
                    if await checkbox.is_checked():
                        await labels.nth(i).click()
                uploaded = await self.upload_image(field, translated, issue)
                if (await self.image_previews(field))[:1] == [uploaded]:
                    return uploaded, uploaded if white else None
                raise ListingIncomplete(issue)
        raise ListingIncomplete(ListingIssue(field="产品主图", message="未匹配到可设为首图的白底或纯黑底图"))

    def marketing_slot(self, label):
        return self.field("营销图片").locator(".market-img-item").filter(has_text=re.compile(label)).first

    async def marketing_image(self, label):
        slot = self.marketing_slot(label)
        target = [800, 800] if label == "白底图" else [750, 1000]
        return await slot.evaluate_all(r"""(slots, [width, height]) => slots.some(slot => {
            const dims = slot.innerText.match(/(\d{2,5})\s*[xX×*]\s*(\d{2,5})/);
            return [...slot.querySelectorAll("img")].some(e => {
                if (!e.complete || !e.naturalWidth || !e.getClientRects().length || e.closest(".no-img-status")) return false;
                const w = dims ? Number(dims[1]) : e.naturalWidth;
                const h = dims ? Number(dims[2]) : e.naturalHeight;
                return w >= width && h >= height && Math.abs(w / h - width / height) < 0.015;
            });
        })""", target)

    async def add_white_image(self, slot, url):
        async with UploadTrace(self.failure_screenshots, self.page, slot, "营销白底图") as trace:
            await trace.shot("01-before")
            await self._add_white_image(slot, url, trace)

    async def _add_white_image(self, slot, url, trace):
        await slot.locator(".no-img-status").hover(timeout=3500)
        await self.page.get_by_text("网络图片", exact=True).filter(visible=True).click(timeout=3500)
        dialog = self.page.locator(".ant-modal:visible").filter(has_text="从网络地址")
        try:
            await dialog.locator("textarea:visible").fill(url, timeout=4000)
            trace.log("submit_network_image")
            await dialog.get_by_role("button", name="添加", exact=True).click(timeout=4000)
            await trace.shot("02-submitted")
            await dialog.wait_for(state="hidden", timeout=5000)
        finally:
            if await dialog.count() == 1:
                with suppress(BrowserError):
                    await dialog.get_by_role("button", name="取消", exact=True).click(timeout=2500)

    async def scene_key(self):
        urls = await self.image_previews(self.marketing_slot("场景图"))
        return image_key(urls[0]) if len(urls) == 1 else ""

    async def fill_marketing(self, white_url=None):
        field = self.field("营销图片")
        if not await field.count():
            raise ListingIncomplete(ListingIssue(field="营销图片", message="当前类目未找到白底图和场景图入口"))
        await field.scroll_into_view_if_needed(timeout=4000)
        names = ("白底图", "场景图")
        if white_url and not await self.marketing_image("白底图"):
            try:
                await self.add_white_image(self.marketing_slot("白底图"), white_url)
            except (BrowserError, ListingIncomplete):
                pass  # 上传未确认时仍尝试店小秘生成。
        regenerate = bool(self.saved_images.get("translated_primary"))
        missing = [name for name in names if not await self.marketing_image(name)]
        if not missing and not regenerate:
            return
        generate = field.get_by_text("一键生成", exact=True).filter(visible=True)
        if await generate.count() != 1:
            raise ListingIncomplete(ListingIssue(field="营销图片", message="未找到唯一的一键生成按钮"))
        previous = ""
        if regenerate and "场景图" not in missing:
            previous = await self.scene_key()
            scene = self.marketing_slot("场景图")
            delete = scene.locator(".icon_delete:visible")
            if await delete.count() != 1:
                raise ListingIncomplete(ListingIssue(field="营销场景图", message="未找到唯一的旧场景图删除按钮"))
            await delete.click(timeout=4000)
            await expect(scene.locator(".no-img-status")).to_be_visible(timeout=5000)
        await generate.click()
        for _ in range(120):
            missing = [name for name in names if not await self.marketing_image(name)]
            if not missing:
                if not regenerate:
                    return
                current = await self.scene_key()
                if current and current != previous:
                    self.saved_images["scene_key"] = current
                    return
            await asyncio.sleep(0.25)
        if not missing:
            raise ListingIncomplete(ListingIssue(field="营销场景图", message="生成后仍为原图或未确认新场景图地址"))
        raise ListingIncomplete(*(ListingIssue(field=f"营销{name}", message="一键生成后 30 秒内未确认图片及尺寸")
                                  for name in missing))

    async def fill_customs(self, material):
        field = self.field("海关监管属性")

        async def inline_codes():
            values = await self.customs_values(field)
            return [code for code in values.get("税率代码", [])
                    if re.search(r"(?<!\d)\d{6,12}(?!\d)", code)]

        trace = UploadTrace(self.failure_screenshots, self.page, field, "海关监管")
        if codes := await inline_codes():
            trace.log("existing_code")
            return {"税率代码": codes}
        add = field.get_by_role("button", name=re.compile(r"^(添加|编辑|修改|更新)海关监管$"))
        if await add.count() != 1:
            raise ListingIncomplete(ListingIssue(field="海关监管属性", message="未定位到全球海关监管表单入口"))
        mode = field.get_by_role("radio", name="添加全球海关监管属性")
        if await mode.count() == 1 and not await mode.is_checked():
            await mode.check()
        button = re.sub(r"\s+", "", await add.inner_text(timeout=3000))
        # Both adding and updating can populate the inline summary without a modal.
        dialog = None
        if button != "更新海关监管":
            dialog = self.page.locator('[role="dialog"]:visible,.ant-drawer-content:visible').filter(
                has_text=re.compile("海关监管|税率代码")
            )
        for attempt in range(2):
            if dialog is not None and await dialog.count() == 1:
                break
            # 切换添加方式或等待重试期间，页面可能已经回显代码。
            if codes := await inline_codes():
                return {"税率代码": codes}
            if attempt and dialog is not None and await self.page.locator("#dPageLoading:visible").count():
                raise ListingIncomplete(ListingIssue(field="海关监管属性", message="添加请求仍在加载，未重复点击"))
            trace.log("click", button=button, attempt=attempt + 1)
            with suppress(BrowserError):
                await add.click(timeout=5000)
            for _ in range(12 if dialog is None else 40):
                await asyncio.sleep(.25)
                if dialog is not None and await dialog.count() == 1:
                    break
                try:
                    codes = await inline_codes()
                except BrowserError:
                    continue
                if codes:
                    trace.log("code_after_click")
                    if dialog is not None:
                        # 添加后可能先回显税号，再异步打开表单。已有代码的入口不经过这里。
                        loading = self.page.locator("#dPageLoading:visible,.ant-spin-spinning:visible")
                        for _ in range(80):
                            if await dialog.count() or not await loading.count():
                                break
                            await asyncio.sleep(.25)
                        if await dialog.count() == 1:
                            break
                        if await loading.count():
                            raise ListingIncomplete(ListingIssue(field="海关监管属性",
                                message="添加后税率代码已回显，但加载遮罩持续超过 20 秒，未确认弹窗状态"))
                    return {"税率代码": codes}
            else:
                continue
            break
        else:
            raise ListingIncomplete(ListingIssue(
                field="海关监管属性", message=f"{button}重试后仍未读到税率代码，也未确认可填写的表单，请核对编辑页",
            ))
        trace.log("dialog")
        controls = dialog.locator(FIELD_SELECTOR).filter(has=self.page.locator(".ant-select-selector:visible"))
        for item in await controls.all():
            labels = item.locator("label")
            label = (await labels.first.inner_text()).strip() if await labels.count() else ""
            selector = item.locator(".ant-select-selector:visible")
            if not label or await selector.count() != 1:
                continue
            selected = selector.locator(".ant-select-selection-item")
            current = (await selected.first.inner_text()).strip() if await selected.count() else ""
            fallback = re.compile(r"^\s*(其他|其它|Other)(?:\s|[（(]|$)", re.I)
            expected = None
            if "年龄" in label:
                expected = re.compile(r"18\s*(?:\+|(?:周)?岁(?:及|或)?以上|and above|or older)", re.I)
            elif "材质" in label or "材料" in label:
                if not material:
                    continue
                expected = re.compile(r"^\s*" + re.escape(material) + r"(?:\s*$|\s*[（(])", re.I)
            if current and (expected is None or expected.search(current)):
                continue
            await selector.click()
            candidates = self.options.filter(has_text=expected or fallback)
            with suppress(BrowserError):
                await candidates.first.wait_for(timeout=1000)
            if await candidates.count() == 1:
                await candidates.click()
            else:
                await self.page.keyboard.press("Escape")
                if expected is not None and current:
                    raise ListingIncomplete(ListingIssue(field=f"海关监管属性 · {label}"[:100], message="当前值和刊登资料不一致，且没有可靠的替代选项"))
        filled = await self.customs_values(dialog)
        if not filled:
            raise ListingIncomplete(ListingIssue(field="海关监管属性", message="未读到可确认的默认海关资料"))
        await dialog.get_by_role("button", name=CONFIRM).click()
        try:
            await expect(dialog).not_to_be_visible(timeout=4000)
        except AssertionError:
            issues = await self.validation_issues(dialog.locator(".ant-form-item-explain-error:visible,[class*='error']:visible"))
            raise ListingIncomplete(*(issues or [ListingIssue(field="海关监管属性", message="店小秘未接受默认项，请核对类目要求")]))
        return filled

    async def customs_values(self, dialog):
        values = await dialog.locator(FIELD_SELECTOR).evaluate_all(r"""fields => Object.fromEntries(fields.flatMap(field => {
            const label = field.querySelector('label')?.innerText.trim();
            const values = [...field.querySelectorAll('.ant-select-selection-item,input:not([type=search]):not([type=radio]):not([type=checkbox]):not([type=hidden]),textarea')]
                .filter(e => e.getClientRects().length)
                .map(e => (e.value ?? e.innerText).trim()).filter(Boolean);
            if (!values.length && label === '税率代码') {
                const code = field.innerText.match(/\b\d{6,12}\b/)?.[0];
                if (code) values.push(code);
            }
            if (!values.length && label && label !== '税率代码') {
                const value = field.querySelector('.ant-form-item-control-input-content')?.innerText.trim();
                if (value && !/^(请|--)/.test(value)) values.push(value);
            }
            return label && values.length ? [[label, values]] : [];
        }))""")
        if not values.get("税率代码"):
            text = await dialog.inner_text(timeout=2500)
            code = re.search(r"税率代码[\s：:]*([0-9]{6,12})(?!\d)", text)
            if code:
                values["税率代码"] = [code[1]]
        return values

    async def fill_compliance(self):
        chosen = {}
        issues = []
        for name in COMPLIANCE:
            field = self.field(name)
            selector = field.locator(".ant-select-selector:visible")
            if not await field.count():
                continue
            if await selector.count() == 1:
                selected = selector.locator(".ant-select-selection-item")
                if not await selected.count():
                    await selector.click()
                    options = self.page.locator(".ant-select-dropdown:visible .ant-select-item-option:not(.ant-select-item-option-disabled) .ant-select-item-option-content").filter(
                        has_not_text=re.compile(r"请选择|^\s*(?:无|不绑定|不适用)\s*$")
                    )
                    with suppress(BrowserError):
                        await options.first.wait_for(timeout=1500)
                    if await options.count():
                        await options.first.click()
                    else:
                        await self.page.keyboard.press("Escape")
                if await selected.count() == 1:
                    chosen[name] = (await selected.inner_text()).strip()
                    continue
            issues.append(ListingIssue(field=name, message="店铺未返回可选的默认合规资料"))
        self.issues.extend(issues)
        return chosen

    async def ready_stock_grid(self, variants):
        """The editor renders a single-SKU placeholder before mounting the variation grid."""
        table = self.page.get_by_text("供货价(CNY)", exact=True).first.locator("xpath=ancestor::table[1]")
        rows = table.locator("tbody tr").filter(has=self.page.locator("input[name=variationSku]"))
        expected = {v.sku_code for v in variants}
        previous = None
        for _ in range(60):
            codes = await rows.locator("input[name=variationSku]").evaluate_all("ns => ns.map(n => n.value)")
            current = None
            if len(codes) == len(variants) and set(codes) == expected and len(expected) == len(variants):
                try:
                    column = await self.stock_column(table)
                    current = (codes, column)
                except ListingIncomplete:
                    pass
                if current and current == previous:
                    return rows, codes, column
            previous = current
            await asyncio.sleep(0.25)
        raise PageResultUnknown("待发布规格编码或库存列未稳定，无法逐项确认")

    async def verify_saved(self, listing, compliance, warehouses=None, saved_images=None):
        issues = list((saved_images or {}).get("repair_issues", []))
        if saved_images is not None:
            saved_images["confirmed_skus"] = set()
        if listing.title is not None:
            try:
                await expect(self.field("产品标题").locator("input[type=text]")).to_have_value(listing.title, timeout=8000)
            except AssertionError:
                issues.append(ListingIssue(field="产品标题", message="重新打开待发布后与生成标题不一致"))
        body = self.description()
        if listing.description is not None or listing.localized_images:
            await body.wait_for()
            if (await body.inner_text()).strip():
                issues.append(ListingIssue(field="PC端描述", message="重新打开待发布后仍有介绍文字"))
        if saved_images and "description" in saved_images:
            urls = await body.locator("img").evaluate_all("images => images.map(img => img.getAttribute('src'))")
            if not all(map(detail_link, urls)) or urls != saved_images.get("description"):
                issues.append(ListingIssue(field="详情图", message="待发布内的详情图与提交内容不一致"))
        if saved_images and saved_images.get("gallery_unconfirmed"):
            positions = "、".join(map(str, saved_images["gallery_unconfirmed"]))
            issues.append(ListingIssue(field="主图库", message=f"待发布未确认第 {positions} 张英文图替换"))
        if saved_images and "gallery" in saved_images:
            expected = list(map(image_key, saved_images["gallery"]))
            gallery = await self.wait_for_gallery_readback()
            for _ in range(10):
                actual = list(map(image_key, await self.selected_gallery(gallery)))
                if actual == expected:
                    break
                await asyncio.sleep(.3)
            else:
                positions = [str(n+1) for n in range(max(len(expected), len(actual)))
                             if expected[n:n+1] != actual[n:n+1]]
                issues.append(ListingIssue(field="主图库", message=(
                    f"保存前选用 {len(expected)} 张，回查 {len(actual)} 张，差异位置 {','.join(positions)}"
                )[:240]))
        if saved_images and "primary" in saved_images:
            if "gallery" not in saved_images and not await self.wait_image(self.field("产品图片"), saved_images["primary"], first=True):
                issues.append(ListingIssue(field="主图", message="待发布内的首图与提交内容不一致"))
        rows, codes, column = await self.ready_stock_grid(listing.variants)
        expected_codes = {variant.sku_code for variant in listing.variants}
        cells = {code: rows.nth(index).locator("td").nth(column) for index, code in enumerate(codes)}
        for variant in listing.variants:
            if variant.omit_image and variant.name:
                names = self.page.locator("tr input[maxlength='20']:visible")
                values = await names.evaluate_all("ns => ns.map(n => n.value)")
                expected_name = variant.name.replace(" ", "-")
                if values.count(expected_name) != 1 or await names.nth(values.index(expected_name)).locator(
                    "xpath=ancestor::tr[1]"
                ).locator(".image-box .single-image .icon_delete").count():
                    issues.append(ListingIssue(field="规格图", sku=variant.sku_code, message="未确认失效图片已清空"))
            expected_image = (saved_images or {}).get("variants", {}).get(variant.sku_code)
            unresolved = variant.sku_code in (saved_images or {}).get("unconfirmed", ())
            if (expected_image or unresolved) and variant.sku_code in codes:
                name = variant.name.replace(" ", "-") if variant.name else None
                parameters = self.page.locator("tr input[maxlength='20']:visible")
                indexes = await parameters.evaluate_all(
                    "ns => ns.map(n => n.value)"
                )
                scope = rows.nth(codes.index(variant.sku_code))
                if indexes.count(name) == 1:
                    scope = parameters.nth(indexes.index(name)).locator("xpath=ancestor::tr[1]")
                if unresolved and indexes.count(name) == 1 and codes.count(variant.sku_code) == 1:
                    image = next((i for i in (*listing.images, *listing.sku_images) if i.url == variant.image), None)
                    if await self.matching_sku_preview(await self.image_previews(scope), image):
                        saved_images["confirmed_skus"].add(variant.sku_code)
                if (expected_image and variant.sku_code not in saved_images["confirmed_skus"]
                        and not await self.wait_image(scope, expected_image)):
                    issues.append(ListingIssue(field="规格图", sku=variant.sku_code, message="待发布内的规格图与提交内容不一致"))
            cell = cells.get(variant.sku_code)
            if cell is None or await self.stock_value(cell) != variant.stock:
                issues.append(ListingIssue(field="库存", sku=variant.sku_code, message="重新打开待发布后库存与预期不一致"))
                continue
            if warehouses and (warehouse := warehouses.get(variant.sku_code)):
                try:
                    dialog = await self.stock_dialog(cell)
                    try:
                        value = await self.warehouse_input(dialog, warehouse).input_value()
                    finally:
                        await dialog.get_by_role("button", name=re.compile(r"取\s*消")).click()
                        await dialog.wait_for(state="hidden")
                except BrowserError as exc:
                    raise PageResultUnknown(f"仓库库存弹窗未就绪（{variant.sku_code}）") from exc
                if value != str(variant.stock):
                    issues.append(ListingIssue(field="仓库库存", sku=variant.sku_code,
                                               message=f"重新打开待发布后，{warehouse}库存与预期不一致"))
        if len(codes) != len(expected_codes) or set(codes) != expected_codes:
            issues.append(ListingIssue(field="变种", message="待发布的规格与有库存的规格不一致"))
        for name in ("白底图", "场景图"):
            image = self.marketing_slot(name).locator("img:visible").first
            with suppress(BrowserError):
                await image.scroll_into_view_if_needed(timeout=2200)
            if not await self.marketing_image(name):
                issues.append(ListingIssue(field=f"营销{name}", message="待发布中未查到图片"))
            elif name == "场景图" and (saved_images or {}).get("scene_key"):
                for _ in range(12):
                    if await self.scene_key() == saved_images["scene_key"]:
                        break
                    await asyncio.sleep(.25)
                else:
                    issues.append(ListingIssue(field="营销场景图", message="待发布场景图与本次生成的图片不一致"))
        for name, value in compliance.items():
            selected = self.field(name).locator(".ant-select-selection-item:visible")
            if await selected.count() != 1 or (await selected.inner_text()).strip() != value:
                issues.append(ListingIssue(field=name, message="待发布中未确认保存的合规资料"))
        if issues:
            raise ListingIncomplete(*issues)

    async def save_with_dimensions(self, button):
        try:
            return await self.save(button)
        except ListingIncomplete as exc:
            required = {i.sku for i in exc.issues if i.field == "包装尺寸" and i.sku
                        and "缺少长、宽、高" in (i.message or "")}
            changed = False
            for code, row in self.empty_packages.items():
                if code not in required:
                    continue
                inputs = [row.locator(f"input[name=variation{key}]") for key in ("Length", "Width", "Height")]
                values = [(await box.input_value()).strip() for box in inputs]
                if any(values):
                    continue
                for box in inputs:
                    await box.fill("999")
                    await box.press("Tab")
                self.issues.append(ListingIssue(
                    field="包装尺寸", sku=code, message="来源未提供长宽高，草稿使用 999×999×999 占位，发布前须核实替换",
                ))
                changed = True
            if not changed:
                raise
        # 仅在明确的缺尺寸校验后补填一次，超时和不明结果不重试。
        await self.save(button)

    async def save(self, button=PENDING_BUTTON):
        page = self.page
        # A failed upload may leave an editor-generated preview even after the dialog closed.
        if await page.locator("iframe.cke_wysiwyg_frame:visible").count():
            sources = await self.description().locator("img").evaluate_all(
                "ns => ns.map(n => n.getAttribute('src'))"
            )
            if not all(map(detail_link, sources)):
                raise ListingIncomplete(ListingIssue(field="详情图", message="仍有内嵌图片或临时地址，未提交"))
        errors = page.locator(".ant-form-item-explain-error:visible,[class*='error']:visible")
        success_text = r"保存成功|修改成功|产品编辑成功" if button == "保存" else r"产品已移入待发布"
        success = page.get_by_text(re.compile(success_text))
        responses = []

        def observe(response):
            target = urlsplit(response.url)
            if response.request.method == "POST" and target.hostname in DOMAINS and target.path == SAVE_PATH:
                responses.append(response)

        page.on("response", observe)
        try:
            await self.check_gallery_before_save()
            await page.get_by_role("button", name=button, exact=True).first.click()
            for _ in range(40):
                if responses and await success.first.is_visible():
                    return
                issues = await self.validation_issues(errors)
                if issues:
                    raise ListingIncomplete(*issues)
                if responses and not responses[0].ok:
                    break
                await asyncio.sleep(0.25)
        finally:
            page.remove_listener("response", observe)
        raise PageResultUnknown("保存响应未能确认")

    def package_issues(self, missing):
        if len(missing) == len(self.package_codes):
            issues = [
                ListingIssue(field="包装尺寸", sku=code, message="店小秘要求完整包装尺寸，缺少" + "、".join(labels))
                for code, labels in zip(self.package_codes, missing, strict=True) if labels
            ]
            if issues:
                return issues
        return [ListingIssue(field="包装尺寸", message="店小秘表单要求完整包装尺寸，无法确定缺项对应的规格，未自动补填")]

    async def validation_issues(self, errors):
        fields = await errors.evaluate_all(r"""es => es.flatMap(e => {
          const message = e.innerText?.trim().split('\n')[0];
          if (message?.includes("产品描述不能为空")) return [["PC端描述", "产品描述不能为空"]];
          if (!message || message.length > 160 || !/请选择|请输入|请完善|至少|必填/.test(message)) return [];
          if (message.includes("包装尺寸")) return [["包装尺寸", message]];
          const form = e.closest('.ant-form-item,.d-form-item');
          return [[form?.querySelector('label')?.innerText?.trim() || '', message]];
        })""")
        issues = []
        if any("请输入完整的包装尺寸" in message for _, message in fields):
            rows = self.page.locator("tr").filter(has=self.page.locator("input[name=variationWeight]"))
            missing = await rows.evaluate_all("""rows => rows.map(row =>
                [['variationLength','长'],['variationWidth','宽'],['variationHeight','高']]
                .filter(([name]) => !row.querySelector('input[name='+name+']')?.value.trim())
                .map(([,label]) => label))""")
            issues.extend(self.package_issues(missing))
            fields = [(label, message) for label, message in fields if "请输入完整的包装尺寸" not in message]
        for label, message in dict.fromkeys(map(tuple, fields)):
            field = "物流属性" if "物流属性" in message else label or message.removeprefix("错误：")
            issues.append(ListingIssue(field=field[:100], message=f"店小秘表单校验：{message}"[:240]))
        return issues
