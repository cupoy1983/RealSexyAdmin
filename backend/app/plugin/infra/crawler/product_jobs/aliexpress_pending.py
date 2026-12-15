"""速卖通全托管刊登编辑和待发布回查。"""

import asyncio
import base64
import logging
import re
from contextlib import suppress
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

import httpx
from playwright.async_api import Error as BrowserError
from playwright.async_api import expect

from app.plugin.module_product.dianxiaomi_workflow import (
    MATERIAL_ALIASES,
    ListingIncomplete,
    ListingIssue,
    PageResultUnknown,
    PendingListing,
)

from .dianxiaomi_page import DOMAINS, MAIN_ROWS, DianxiaomiPages, watch_notices
from .jit_warehouse import choose_jit_warehouse

PENDING_PATH = "/web/smtChoice/offline"
EDIT_PATH = "/web/smtChoice/edit"
SAVE_PATH = "/api/choiceProduct/add.json"
PENDING_BUTTON = "保存并移入待发布"
CONFIRM = re.compile(r"确\s*定")
FIELD_SELECTOR = ".ant-form-item:visible,.d-form-item:visible"
COMPLIANCE = ("欧盟责任人", "土耳其责任人", "品牌制造商")


def image_key(url: str) -> str:
    # 店小秘可能代理缩略图，保留可识别的同一源图文件名。
    path = unquote(urlsplit(url).path)
    key = re.search(r"O1CN[A-Za-z0-9_]+\.(?:jpg|jpeg|png|webp)", path, re.I)
    return key.group(0).casefold() if key else PurePosixPath(path).name.casefold()


def option_label(value: str) -> str:
    return re.sub(r"\s+", "", value).replace("（", "(").replace("）", ")").casefold()


def is_pumps_category(category: str) -> bool:
    return option_label(category) in {
        "阴茎增大", "pumps&enlargers", "阴茎增大(pumps&enlargers)", "pumps&enlargers(阴茎增大)",
    }


class AliexpressPendingPages(DianxiaomiPages):
    def __init__(self, page, draft_names):
        super().__init__(page, draft_names)
        self.pending_fields = {}
        self.categories = {}

    async def find_pending(self, source_url, shop):
        expected = self.pending_fields.pop((source_url, shop), None)
        # Retry the read only. A second list hit alone is never proof that the editor saved the changes.
        for delay in ((0, 2, 5) if expected is not None else (0,)):
            if delay:
                await asyncio.sleep(delay)
            try:
                return await self._read_pending(source_url, shop, expected)
            except PageResultUnknown:
                if expected is None or delay == 5:
                    raise

    async def _read_pending(self, source_url, shop, expected):
        stage = "待发布列表"
        try:
            record = await self._find_claim(source_url, shop, PENDING_PATH)
            if expected is None:
                return record
            if not record:
                raise PageResultUnknown("保存后尚未查到待发布记录")
            listing, category, customs, compliance, warehouses, saved_images = expected
            if saved_images.get("record_id", record) != record:
                raise PageResultUnknown("待发布记录已变更")
            stage = "待发布编辑页"
            editor = await self.open_editor(source_url, shop, record)
            try:
                form = ListingForm(editor)
                await form.verify_identity(self.draft_names[shop], source_url)
                # Consume the write permission before attempting repair. Read retries cannot save twice.
                if saved_images.pop("repair_allowed", False):
                    stage = "规格图补传"
                    if await form.repair_missing_images(listing, saved_images):
                        await editor.close()
                        if await self._find_claim(source_url, shop, PENDING_PATH) != record:
                            raise PageResultUnknown("补图后待发布记录已变更")
                        editor = await self.open_editor(source_url, shop, record)
                        form = ListingForm(editor)
                        await form.verify_identity(self.draft_names[shop], source_url)
                stage = "待发布字段"
                await form.verify_saved(listing, customs, compliance, warehouses, saved_images)
                if category:
                    try:
                        await expect(form.category_selection()).to_have_text(category, timeout=10000)
                    except AssertionError as exc:
                        raise ListingIncomplete(ListingIssue(field="产品分类", message="待发布中未确认保存的类目")) from exc
            finally:
                with suppress(BrowserError):
                    await editor.close()
            return record
        except BrowserError as exc:
            raise PageResultUnknown(f"{stage}回查未就绪（{type(exc).__name__}）") from exc

    async def open_editor(self, source_url, shop, record):
        row = self._source_rows(source_url).and_(self.page.locator(MAIN_ROWS)).filter(
            has=self.page.get_by_text(f"「{self.draft_names[shop]}」", exact=True)
        )
        if await row.count() != 1 or await row.get_attribute("rowid") != record:
            raise PageResultUnknown("无法唯一定位待编辑商品")
        async with self.page.context.expect_page(timeout=18000) as opened:
            await row.get_by_text("编辑", exact=True).click()
            skip = self.page.get_by_role("button", name="跳过，去编辑产品", exact=True)
            with suppress(BrowserError):
                await skip.click(timeout=2500)
        editor = await opened.value
        await watch_notices(editor)
        editor.set_default_timeout(8000)
        try:
            await editor.wait_for_url(lambda u: urlsplit(u).hostname in DOMAINS and urlsplit(u).path == EDIT_PATH)
        except BrowserError:
            await editor.close()
            raise
        return editor

    async def save_pending(self, source_url, shop, listing: PendingListing):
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
            editor = await self.open_editor(source_url, shop, record)
            form = ListingForm(editor)
            await form.verify_identity(self.draft_names[shop], source_url)
            if button == "保存":
                # A populated title may appear before the saved category. Never replace it with a recommendation.
                form.keep_category = True
            customs, compliance = await form.fill(listing)
            selection = form.category_selection()
            category = ""
            with suppress(BrowserError):
                if await selection.count() == 1:
                    category = (await selection.inner_text(timeout=2000)).strip()
            if category:
                self.categories[source_url, shop] = category
            self.pending_fields[source_url, shop] = (listing, category, customs, compliance, form.stock_warehouses, form.saved_images)
            try:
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


class ListingForm:
    def __init__(self, page):
        self.package_codes = []
        self.empty_packages = {}
        self.stock_warehouses = {}
        self.saved_images = {}
        self.keep_category = False
        self.issues = []
        self.page = page
        self.options = page.locator(".ant-select-item-option-content:visible")

    def field(self, label):
        return self.page.locator(FIELD_SELECTOR).filter(has_text=re.compile("^" + re.escape(label))).first

    def description(self):
        return self.page.frame_locator("iframe.cke_wysiwyg_frame:visible").first.locator("body[contenteditable=true]")

    async def verify_identity(self, shop, source):
        await self.field("店铺名称").get_by_text(shop, exact=True).first.wait_for()
        source_input = self.page.locator("input[name=sourceUrl]:visible")
        await source_input.wait_for()
        if await source_input.input_value() != source:
            raise PageResultUnknown("编辑页的来源商品或店铺已变化")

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

    async def category(self, *, refresh=False):
        field = self.field("产品分类")
        title = self.field("产品标题").locator("input[type=text]")
        selected = self.category_selection()
        dialog = self.page.get_by_role("dialog").filter(
            visible=True, has=self.page.get_by_text("速卖通平台推荐分类", exact=True)
        )
        try:
            await expect(title).not_to_have_value("", timeout=10000)
            if self.keep_category:
                await selected.wait_for(state="visible", timeout=10000)
                return
            if not refresh and await selected.count():
                return
            await field.get_by_text("自动识别分类", exact=True).click()
            recommendation = dialog.locator(".ant-radio-wrapper:visible").filter(
                has_text=re.compile(r"[^>\n]+>[^>\n]+>[^>\n]+")
            ).first
            await recommendation.wait_for(timeout=12000)
            leaf = (await recommendation.inner_text()).rsplit(">", 1)[-1].strip()
            await recommendation.click()
            await expect(recommendation.get_by_role("radio")).to_be_checked(timeout=4000)
            await dialog.get_by_role("button", name=CONFIRM).click()
            await dialog.wait_for(state="hidden")
            match = re.fullmatch(r"(.+)\(([^()]+)\)", leaf)
            options = [leaf, f"{match[2]}({match[1].strip()})"] if match else [leaf]
            pattern = re.compile(r"^\s*(?:" + "|".join(map(re.escape, options)) + r")\s*$", re.I)
            await expect(selected).to_have_text(pattern, timeout=10000)
        except (AssertionError, BrowserError) as exc:
            raise ListingIncomplete(ListingIssue(field="产品分类", message="店小秘未确认应用推荐的末级类目")) from exc

    async def attempt(self, field, operation, *args, sku=None, **kwargs):
        try:
            value = await operation(*args, **kwargs)
            if value is False:
                self.issues.append(ListingIssue(field=field, sku=sku, message="找不到与来源或配置一致的表单选项"))
            return value
        except ListingIncomplete as exc:
            self.issues.extend(exc.issues)
        except (BrowserError, PageResultUnknown, AssertionError):
            self.issues.append(ListingIssue(field=field, sku=sku, message="表单控件操作失败或未能确认结果"))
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

    async def fill(self, listing):
        await self.attempt("产品分类", self.category)
        if listing.title is not None:
            await self.attempt("产品标题", self.field("产品标题").locator("input[type=text]").fill, listing.title)
        pumps = False
        if await self.field("产品分类").count():
            with suppress(BrowserError):
                selected = await self.category_selection().all_inner_texts()
                pumps = len(selected) == 1 and is_pumps_category(selected[0])
        category_defaults = (
            ("高关注化学品", "无"), ("产地（国家或地区）", "中国大陆"), ("是否性暗示", "否"),
        ) if pumps else ()
        for label, value in (
            ("备货类型", "国内履约"), ("品牌(Brand Name)", None), *category_defaults, ("是否暴露图片", "否"),
            ("中国省份", "浙江"), ("适用年龄", "18+"),
        ):
            if await self.field(label).count():
                if label == "品牌(Brand Name)":
                    await self.attempt(label, self.choose_brand, label, allow_sync=pumps)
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
            await self.attempt("自定义属性", self.clear_custom_attributes)
            await self.attempt("规格", self.fill_variants, listing.variants, listing.shipping_origin, sku_images)
        if listing.description is not None or listing.localized_images:
            await self.attempt("PC端描述", self.fill_description, listing)
        white_url = await self.attempt("产品主图", self.fill_primary, listing.images)
        if listing.localized_images and white_url and not self.saved_images.get("marketing_only"):
            self.saved_images["primary"] = white_url
        await self.attempt("营销图片", self.fill_marketing, white_url)
        customs = await self.attempt("海关监管属性", self.fill_customs, listing.material)
        compliance = await self.attempt("合规信息", self.fill_compliance)
        return customs or {}, compliance or {}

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
                stage = "等待上传回调"
                async with self.page.expect_response(
                    lambda r: urlsplit(r.url).path.endswith("/cosDxmCallBack.json")
                    and r.request.method == "POST", timeout=20000,
                ) as callback:
                    await file.set_files({
                        "name": f"detail-{number}.jpg", "mimeType": "image/jpeg",
                        "buffer": base64.b64decode(image.translated_jpeg, validate=True),
                    })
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
                stage = "确认详情图上传"
                await dialog.get_by_role("button", name=CONFIRM).click(timeout=10000)
                await dialog.wait_for(state="hidden", timeout=10000)
                stage = "读取编辑器链接"
                for _ in range(30):
                    links = await added()
                    if len(links) == 1:
                        return links.pop()
                    if links:
                        failures.append("出现多个新增链接，无法确定对应图片")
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
        if not urls:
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

    async def fill_variants(self, variants, shipping_origin, sku_images=None):
        headings = self.page.get_by_text("供货价(CNY)", exact=True)
        if not await headings.count():
            raise ListingIncomplete(ListingIssue(field="供货价币种", message="需提供店铺币种的核算规则"))
        table = headings.first.locator("xpath=ancestor::table[1]")
        goods = self.page.get_by_text("重量（kg）", exact=True).first.locator("xpath=ancestor::table[1]")
        swatches = self.page.locator(".sku-checkbox:visible")
        if await swatches.count():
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
        names = self.page.locator("input[maxlength='20']:visible")
        if await sku_rows.count() != len(variants) or await goods_rows.count() != len(variants):
            raise ListingIncomplete(ListingIssue(field="变种", message="店小秘规格行与商品 SKU 数不一致"))
        if len(variants) > 1 and await names.count() != len(variants):
            raise ListingIncomplete(ListingIssue(field="变种名称", message="未能唯一定位各规格的自定义名称"))

        def row_keys(rows):
            return rows.evaluate_all("rs => rs.map(r => r.cells[1]?.innerText.trim() || '')")

        sku_keys, goods_keys = await row_keys(sku_rows), await row_keys(goods_rows)
        if len(variants) > 1 and (sku_keys != goods_keys or len(set(sku_keys)) != len(variants) or not all(sku_keys)):
            raise ListingIncomplete(ListingIssue(field="变种", message="无法确认供货价和包装资料属于同一规格"))
        if await names.count() == len(variants) and len(variants) > 1:
            name_rows = await names.evaluate_all("""inputs => inputs.map(input => [
                input.closest('tr')?.cells[0]?.innerText.trim() || '',
                '(' + input.value.trim() + ')',
            ])""")
            # 已保存的草稿可能显示色名、自定义名或两者。
            if any(key not in (color, custom, f"{color} {custom}")
                   for key, (color, custom) in zip(sku_keys, name_rows, strict=True)):
                raise ListingIncomplete(ListingIssue(field="变种名称", message="无法确认自定义名称对应的规格"))
        saved_codes = await sku_rows.locator("input[name=variationSku]").evaluate_all("inputs => inputs.map(input => input.value)")
        variants_by_code = {variant.sku_code: variant for variant in variants}
        if len(saved_codes) == len(variants) and set(saved_codes) == set(variants_by_code):
            variants = [variants_by_code[code] for code in saved_codes]
        elif len(variants) > 1 and await names.count() == len(variants):
            keys = await names.evaluate_all("""inputs => inputs.map(i =>
                i.closest('tr')?.querySelector('img')?.src || '')""")
            by_image = {image_key(v.image): v for v in variants if v.image}
            ordered = [image_key(url) for url in keys]
            if len(set(ordered)) == len(variants) and set(ordered) == set(by_image) and "" not in ordered:
                variants = [by_image[key] for key in ordered]
            elif any(key in by_image for key in ordered):
                raise ListingIncomplete(ListingIssue(field="规格", message="变种图片无法唯一对应 SKU，未按行号猜测"))
        self.package_codes = [v.sku_code for v in variants]
        stock_column = await self.attempt("库存列", self.stock_column, table)
        for index, variant in enumerate(variants):
            sku_row, good_row = sku_rows.nth(index), goods_rows.nth(index)
            await self.attempt("SKU 编码", sku_row.locator("input[name=variationSku]").fill,
                               variant.sku_code, sku=variant.sku_code)
            if variant.supply_price_cny is not None:
                await self.attempt("供货价", sku_row.locator("input[name=price]").fill,
                                   f"{variant.supply_price_cny:.2f}", sku=variant.sku_code)
            if await names.count() == len(variants):
                await self.attempt("规格名称", names.nth(index).fill, variant.name.replace(" ", "-"), sku=variant.sku_code)
            if variant.image and sku_images and variant.image in sku_images:
                issue = ListingIssue(field="规格图", sku=variant.sku_code, message="未能在店小秘确认该规格的图片上传")
                image = sku_images.get(variant.image)
                if image and await names.count() == len(variants):
                    parameter = names.nth(index).locator("xpath=ancestor::tr[1]")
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
        await self.bulk_logistics()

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

    async def upload_sku_image(self, scope, image, issue):
        failures = []
        original = set(await self.image_previews(scope))
        for attempt in (1, 2):
            if attempt == 2:
                await asyncio.sleep(1)
                # A delayed preview belongs to the previous attempt. Never overwrite it.
                previews = [url for url in await self.image_previews(scope) if url not in original]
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
        names = self.page.locator("input[maxlength='20']:visible")
        values = await names.evaluate_all("ns => ns.map(n => n.value)")
        saved = saved_images.setdefault("variants", {})
        repaired = False
        problems = []
        for v in listing.variants:
            if not v.image or v.image not in images:
                continue
            name = v.name.replace(" ", "-")
            issue = ListingIssue(field="规格图", sku=v.sku_code, message="无法唯一匹配规格，未补图")
            if (codes.count(v.sku_code) != 1 or values.count(name) != 1
                    or sum(x.name.replace(" ", "-") == name for x in listing.variants) != 1):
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
        stage = "定位上传控件"

        def failure(reason):
            return ListingIncomplete(issue.model_copy(update={"message": stage + "：" + reason}))

        file_input = scope.locator('input[type="file"]')
        count = await file_input.count()
        use_menu = count == 0 and issue.sku is not None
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
            payload = {"name": f"listing.{extension}", "mimeType": mime, "buffer": bytes(content)}
            if use_menu:
                stage = "打开选择图片菜单"
                await scope.get_by_text("选择图片", exact=True).hover(timeout=3500)
                stage = "打开本地图片选择器"
                async with self.page.expect_file_chooser(timeout=5000) as chooser:
                    await self.page.get_by_text("本地图片", exact=True).filter(visible=True).click(timeout=3500)
                picker = await chooser.value
                stage = "提交文件"
                await picker.set_files(payload)
            else:
                stage = "提交文件"
                await file_input.set_input_files(payload)
            stage = "等待店小秘上传预览"
            for _ in range(30):
                added = [url for url in await self.image_previews(scope) if url.startswith("https://") and url not in before]
                if len(added) == 1:
                    return added[0]
                await asyncio.sleep(0.3)
        except (BrowserError, ValueError, httpx.HTTPError) as exc:
            reason = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            raise failure(reason) from exc
        raise failure("9 秒内未出现唯一新图片")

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
        originals = [image for image in images if image.white_background and not image.translated_jpeg]
        white = {image_key(image.url) for image in originals} - {""}
        if not urls:
            # 待发布编辑器直接显示已保存的图片，不显示采集箱的「选用」复选框。
            saved = await field.locator("img:visible").evaluate_all("images => images.map(img => img.currentSrc || img.src)")
            for position, url in enumerate(saved, 1):
                if image_key(url) not in white:
                    continue
                if position != 1:
                    self.saved_images["marketing_only"] = True
                return next(image.url for image in originals if image_key(image.url) == image_key(url))
        index = next((i for i, url in enumerate(urls) if image_key(url) in white), None)
        if index is None:
            translated = next((image for image in images if image.white_background and image.translated_jpeg), None)
            if translated:
                issue = ListingIssue(field="英文白底主图", message="未能在店小秘确认英文图片上传并设为首图")
                if urls and len(urls) != await labels.count():
                    raise ListingIncomplete(issue)
                for i, checkbox in enumerate(await inputs.all()):
                    if await checkbox.is_checked():
                        await labels.nth(i).click()
                uploaded = await self.upload_image(field, translated, issue)
                if (await self.image_previews(field))[:1] == [uploaded]:
                    return uploaded
                raise ListingIncomplete(issue)
        if index is None or len(urls) != await labels.count():
            raise ListingIncomplete(ListingIssue(field="白底主图", message="采集箱内未找到与 AI 筛图一致的白底图，请核对图片"))
        for i, checkbox in enumerate(await inputs.all()):
            if await checkbox.is_checked() != (i == index):
                await labels.nth(i).click()
        return next(image.url for image in originals if image_key(image.url) == image_key(urls[index]))

    def marketing_slot(self, label):
        return self.field("营销图片").locator(".market-img-item").filter(has_text=re.compile(label)).first

    async def marketing_image(self, label):
        images = self.marketing_slot(label).locator("img:visible")
        target = [800, 800] if label == "白底图" else [750, 1000]
        return await images.evaluate_all("""(es, [width, height]) => es.some(e => e.complete
            && e.naturalWidth >= width && e.naturalHeight >= height
            && Math.abs(e.naturalWidth / e.naturalHeight - width / height) < 0.015)""", target)

    async def add_white_image(self, slot, url):
        await slot.locator(".no-img-status").hover(timeout=3500)
        await self.page.get_by_text("网络图片", exact=True).filter(visible=True).click(timeout=3500)
        dialog = self.page.locator(".ant-modal:visible").filter(has_text="从网络地址")
        try:
            await dialog.locator("textarea:visible").fill(url, timeout=4000)
            await dialog.get_by_role("button", name="添加", exact=True).click(timeout=4000)
            await dialog.wait_for(state="hidden", timeout=5000)
        finally:
            if await dialog.count() == 1:
                with suppress(BrowserError):
                    await dialog.get_by_role("button", name="取消", exact=True).click(timeout=2500)

    async def fill_marketing(self, white_url=None):
        field = self.field("营销图片")
        if not await field.count():
            raise ListingIncomplete(ListingIssue(field="营销图片", message="当前类目未找到白底图和场景图入口"))
        if white_url and not await self.marketing_image("白底图"):
            slot = self.marketing_slot("白底图")
            await self.attempt("营销白底图", self.add_white_image, slot, white_url)
        scene = self.marketing_slot("场景图")
        if not await self.marketing_image("场景图"):
            generate = scene.get_by_text("一键生成", exact=True).filter(visible=True)
            if not await generate.count():
                generate = field.get_by_text("一键生成", exact=True).filter(visible=True)
            if await generate.count() == 1:
                await generate.click()
        missing = ["白底图", "场景图"]
        for _ in range(80):
            missing = [name for name in missing if not await self.marketing_image(name)]
            if not missing:
                return
            await asyncio.sleep(0.25)
        raise ListingIncomplete(*(ListingIssue(field=f"营销{name}", message="店小秘未返回符合尺寸要求的图片")
                                  for name in missing))

    async def fill_customs(self, material):
        field = self.field("海关监管属性")
        add = field.get_by_role("button", name=re.compile(r"^(添加|编辑|修改|更新)海关监管$"))
        if await add.count() != 1:
            raise ListingIncomplete(ListingIssue(field="海关监管属性", message="未定位到全球海关监管表单入口"))
        mode = field.get_by_role("radio", name="添加全球海关监管属性")
        if await mode.count() == 1 and not await mode.is_checked():
            await mode.check()
        saved = await self.customs_values(field)
        await add.click()
        dialog = self.page.get_by_role("dialog").filter(visible=True)
        try:
            await dialog.wait_for(timeout=3500 if saved.get("税率代码") else 20000)
        except BrowserError as exc:
            updated = await self.customs_values(field)
            if saved.get("税率代码") and updated == saved:
                return updated
            raise ListingIncomplete(ListingIssue(field="海关监管属性", message="未能打开全球海关监管表单")) from exc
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
        return await dialog.locator(FIELD_SELECTOR).evaluate_all(r"""fields => Object.fromEntries(fields.flatMap(field => {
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

    async def verify_saved(self, listing, customs_values, compliance, warehouses=None, saved_images=None):
        issues = list((saved_images or {}).get("repair_issues", []))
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
        if saved_images and "primary" in saved_images:
            if not await self.wait_image(self.field("产品图片"), saved_images["primary"], first=True):
                issues.append(ListingIssue(field="主图", message="待发布内的首图与提交内容不一致"))
        rows, codes, column = await self.ready_stock_grid(listing.variants)
        expected_codes = {variant.sku_code for variant in listing.variants}
        cells = {code: rows.nth(index).locator("td").nth(column) for index, code in enumerate(codes)}
        for variant in listing.variants:
            expected_image = (saved_images or {}).get("variants", {}).get(variant.sku_code)
            if expected_image and variant.sku_code in codes:
                name = variant.name.replace(" ", "-")
                parameters = self.page.locator("input[maxlength='20']:visible")
                indexes = await parameters.evaluate_all(
                    "ns => ns.map(n => n.value)"
                )
                scope = rows.nth(codes.index(variant.sku_code))
                if indexes.count(name) == 1:
                    scope = parameters.nth(indexes.index(name)).locator("xpath=ancestor::tr[1]")
                if not await self.wait_image(scope, expected_image):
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
        if customs_values:
            customs = self.field("海关监管属性")
            edit = customs.get_by_role("button", name=re.compile(r"^(查看|编辑|修改|更新|添加)海关监管$"))
            actual = await self.customs_values(customs)
            if any(actual.get(name) != value for name, value in customs_values.items()) and await edit.count() == 1:
                await edit.click()
                dialog = self.page.get_by_role("dialog").filter(visible=True)
                await dialog.wait_for(timeout=12000)
                try:
                    for _ in range(24):
                        actual = await self.customs_values(dialog)
                        if all(actual.get(k) == v for k, v in customs_values.items()):
                            break
                        await asyncio.sleep(0.25)
                finally:
                    await self.page.keyboard.press("Escape")
            if any(actual.get(name) != value for name, value in customs_values.items()):
                issues.append(ListingIssue(field="海关监管属性", message="待发布中未确认已填写的海关属性"))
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
        return [ListingIssue(field="包装尺寸", message="请输入完整的包装尺寸")]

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
        return issues + [ListingIssue(field=(label or message.removeprefix("错误："))[:100], message=message)
                for label, message in dict.fromkeys(map(tuple, fields))]
