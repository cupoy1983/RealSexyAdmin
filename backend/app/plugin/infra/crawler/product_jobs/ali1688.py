import asyncio
import os
import ipaddress
import json
import re
import socket
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from ..auth_session import AuthSessionStore
from ..access_signals import inspect_access, classify_access
from ..engine import BrowserJobOptions, run_browser_job
from ..login_service import DEVICE
from ..diagnostics import capture_diagnostic
from ..session_health import SessionHealth

EXTRACT = Path(__file__).with_name('extract_1688.js').read_text(encoding='utf-8')
DETAIL_IMAGES = Path(__file__).with_name('detail_images_1688.js').read_text(encoding='utf-8')
DOMAINS = {'1688.com', 'alibaba.com', 'alicdn.com', 'taobao.com', 'tbcdn.cn', 'alipay.com', 'aliyuncs.com', 'mmstat.com'}


class CollectionFailure(Exception):
    def __init__(self, state, reason, diagnostic=None):
        self.state, self.reason, self.diagnostic = state, reason, diagnostic
        super().__init__(reason)


def money(value):
    if value is None:
        return None
    text = str(value).strip().replace(',', '')
    if not re.fullmatch(r'\d+(?:\.\d{1,8})?', text):
        return None
    try:
        amount = Decimal(text)
        return str(amount) if amount.is_finite() and amount >= 0 else None
    except InvalidOperation:
        return None


def detail_links(urls):
    links = []
    for src in urls or []:
        if not isinstance(src, str) or len(src) > 2048:
            continue
        try:
            url = urlsplit(src)
            if (url.scheme == "https" and not url.username and not url.password and url.port in (None, 443)
                    and (url.hostname == "alicdn.com" or (url.hostname or "").endswith(".alicdn.com"))):
                links.append(src)
        except ValueError:
            continue
    return links


def normalize(raw, request, final_url):
    source_id = re.search(r'/offer/(\d+)\.html', request['url'])[1]
    target = urlsplit(final_url)
    if target.scheme!='https' or target.hostname not in {'detail.1688.com','m.1688.com'} or target.path != f'/offer/{source_id}.html':
        raise CollectionFailure('failed', 'identity_mismatch')
    offers = raw.get('offers', [])
    matching = [o for o in offers if str(o.get('offerId', '')) == source_id]
    identifiers={str(o.get('offerId')) for o in offers if str(o.get('offerId','')).isdigit()}
    if identifiers and not matching:
        raise CollectionFailure('failed', 'identity_mismatch')
    offer = matching[0] if matching else next((o for o in offers if not o.get('offerId')), {})
    offer_title = str(offer.get('subject') or offer.get('offerTitle') or offer.get('title') or '').strip()
    title = offer_title or str(raw.get('title') or '').strip()
    if not title or title in {'阿里巴巴', '1688', '阿里巴巴1688', '1688首页'}:
        raise CollectionFailure('failed', 'unsupported_page')
    prices = []
    for p in raw.get('prices', [])[:50]:
        price = money(p.get('price') if p.get('price') is not None else p.get('discountPrice'))
        minimum = p.get('beginAmount') or p.get('beginNumber') or p.get('startQuantity')
        if price is not None:
            prices.append({'min_quantity': int(minimum) if str(minimum).isdigit() else None, 'price': price,
                           'source': p.get('source', 'page_data')})
    images = []
    for image in raw.get('images', []):
        u = urlsplit(str(image))
        if u.scheme == 'https' and u.hostname and (u.hostname == 'alicdn.com' or u.hostname.endswith('.alicdn.com')) and image not in images:
            images.append(image)
    variants=[]
    for item in raw.get('variants', [])[:1000]:
        variants.append({'source_sku_id': item.get('skuId'), 'source_spec_id': item.get('specId'), 'spec_key': item.get('spec_key'),
                         'price': money(item.get('price') if item.get('price') is not None else item.get('discountPrice')),
                         'available_quantity_raw': item.get('canBookCount'),
                         'weight_raw': item.get('skuWeight'), 'weight_unit': item.get('weight_unit'),
                         'pack_weight': item.get('pack_weight') is True, 'package_size': item.get('package_size') or {}})
    result={'result_version':1,'platform':'1688','source_id':source_id,'url':request['url'],'collected_at':time.time(),
            'title':title[:1000],'images':images,'currency':'CNY','price_tiers':prices,
            'sku':{'properties':raw.get('properties',[])[:30],'variants':variants},
            'weight_raw':raw.get('weight') or offer.get('skuWeight'),'missing_fields':[],
            'warnings':[],'field_sources':{'title':'page_data' if offer_title else 'dom','images':raw.get('image_source','dom') if images else None,'price_tiers':'page_data' if prices else None,'sku':'page_data' if variants else None,'currency':'platform_default'}}
    price_range = raw.get('price_range') or {}
    bounds = {key: money(price_range.get(key)) for key in ('min', 'max')}
    if all(value is not None for value in bounds.values()):
        result['price_range'] = bounds
        result['field_sources']['price_range'] = 'page_data'
    if raw.get('parser'):
        result['parser'] = raw['parser']
        result['page_type'] = 'product_detail'
        result['price_type'] = raw.get('price_type')
        result['weight_unit'] = raw.get('weight_unit')
        result['pack_weight'] = raw.get('pack_weight') is True
    if raw.get('material'):
        result['material'] = raw['material']
    if isinstance(origin := raw.get('shipping_origin'), str) and origin.strip():
        result['shipping_origin'] = origin.strip()[:100]
    if not variants and raw.get('available_quantity_raw') is not None:
        result['available_quantity_raw'] = raw['available_quantity_raw']
    result['missing_fields']=[k for k,v in [('images',images),('price_tiers',prices),('sku',variants),('weight',result['weight_raw'])] if not v]
    if not prices and not result.get('price_range') and not any(v['price'] is not None for v in variants):result['warnings'].append('price_unavailable')
    if not variants:result['warnings'].append('sku_unavailable')
    for key in ['price_tiers']:
        result[key]=list({json.dumps(p,sort_keys=True):p for p in result[key]}.values())
    for key in ['properties','variants']:
        result['sku'][key]=list({json.dumps(p,sort_keys=True):p for p in result['sku'][key]}.values())
    return result


capture = capture_diagnostic


async def read_product_data(page):
    # Meta tags can arrive before hydration. Keep retries bounded, including
    # for single-SKU/no-tier pages, and classify access after the final read.
    raw = await page.evaluate(EXTRACT)
    for _ in range(8):
        if raw.get('offers') and (raw.get('prices') or raw.get('price_range')) and raw.get('variants'):
            break
        await asyncio.sleep(0.5)
        raw = await page.evaluate(EXTRACT)
    return raw


SHOP_LIST_PATH = "/h5/mtop.alibaba.alisite.cbu.server.moduleasyncservice/1.0/"
SHOP_TOTAL = re.compile(r"共\s*(\d+)\s*件相关产品")
SHOP_NEXT = re.compile(r"^(下一页|下页)\s*[>›»]?$")
SHOP_CATALOG = re.compile(r"^(全部商品|全部产品|供应产品|产品列表)$")
SHOP_OFFER_LINKS = 'a[href*="/offer/"]'


def shop_response_products(body):
    """Parse only the public product list from the shop page's own response."""
    if len(body) > 2_000_000:
        return None
    body = body.strip()
    if not body.startswith("{"):
        wrapper = re.fullmatch(r"[\w.$]+\s*\(\s*(\{.*\})\s*\)\s*;?", body, re.S)
        if not wrapper:
            return None
        body = wrapper[1]
    try:
        rows = json.loads(body)["data"]["content"]["offerList"]
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    products = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        offer_id = str(row.get("id", ""))
        if not re.fullmatch(r"[1-9][0-9]{0,19}", offer_id) or not isinstance(row.get("subject"), str):
            continue
        images = row.get("offerImages")
        if isinstance(images, str):
            image = images.split(",")[0]
        elif isinstance(images, list) and images:
            first_image = images[0]
            image = first_image.get("imageURI") if isinstance(first_image, dict) else first_image
        else:
            image = None
        if not isinstance(image, str):
            image = None
        elif image.startswith("//"):
            image = "https:" + image
        elif image.startswith(("img/ibank/", "/img/ibank/")):
            image = "https://cbu01.alicdn.com/" + image.lstrip("/")
        if image and urlsplit(image).scheme != "https":
            image = None
        price = money(row.get("offerPrice"))
        products.append({
            "url": f"https://detail.1688.com/offer/{offer_id}.html",
            "title": row["subject"],
            "image": image,
            "price": float(price) if price is not None else None,
        })
    return products


class ShopListResponses:
    def __init__(self):
        self.pending = asyncio.Queue(maxsize=32)

    def observe(self, response):
        url = urlsplit(response.url)
        if (url.scheme == "https" and url.hostname == "h5api.m.1688.com"
                and url.path == SHOP_LIST_PATH and response.ok and not self.pending.full()):
            self.pending.put_nowait(response)

    async def read(self, seen, timeout=12):
        try:
            async with asyncio.timeout(timeout):
                while True:
                    response = await self.pending.get()
                    try:
                        rows = shop_response_products(await response.text())
                    except Exception:
                        continue
                    if rows is not None and any(row["url"] not in seen for row in rows):
                        return rows
        except TimeoutError:
            return None


async def discover_shop(page, request, site):
    initial_host = urlsplit(request["url"]).hostname
    if urlsplit(page.url).hostname != initial_host:
        raise CollectionFailure("failed", "unsupported_page")
    responses = ShopListResponses()
    page.on("response", responses.observe)
    try:
        return await read_shop_pages(page, request, site, initial_host, responses)
    finally:
        page.remove_listener("response", responses.observe)


async def read_shop_pages(page, request, site, initial_host, responses):
    catalog = page.get_by_text(SHOP_CATALOG).first
    offer_links = page.locator(SHOP_OFFER_LINKS)
    opened_catalog = False
    if not await catalog.is_visible() and not await offer_links.count():
        try:
            await catalog.wait_for(state="visible", timeout=15000)
        except PlaywrightTimeoutError:
            pass
    if await catalog.is_visible():
        await catalog.click(timeout=10000)
        opened_catalog = True
    products = {}
    complete = False
    structured = False
    displayed_total = None
    for pages in range(1, 501):
        if urlsplit(page.url).hostname != initial_host:
            break
        access = await inspect_access(page, site=site, include_password=True)
        if access["state"] == "login_required":
            raise CollectionFailure("needs_login","login_required")
        if access["state"] in {"verification_required","access_denied"}:
            raise CollectionFailure("needs_verification","challenge")
        previous_count = len(products)
        rows = []
        # The current 1688 shop list renders cards without offer anchors.
        # Consume its normal response after clicking the shop tab or the next-page control.
        catalog_page = urlsplit(page.url).path.rstrip("/") == "/page/offerlist.htm"
        if structured or catalog_page or (opened_catalog and not await offer_links.count()):
            structured_rows = await responses.read(products, timeout=20)
            if structured_rows is not None:
                structured = True
                products.update((row["url"], row) for row in structured_rows)
                if displayed_total is None:
                    match = SHOP_TOTAL.search(await page.locator("body").inner_text(timeout=5000))
                    displayed_total = int(match[1]) if match else None
            elif structured:
                break
        if not structured:
            try:
                await page.locator('a[href*="/offer/"]').first.wait_for(state="attached", timeout=10000)
            except Exception:
                break
            rows = await page.locator('a[href*="/offer/"]').evaluate_all(r"""links => links.map(link => {
                const card = link.closest('[data-offer-id], [data-offerid], li, article');
                const priceText = card?.querySelector('[class*="price"]')?.innerText || '';
                const numeric = priceText.replace(/,/g, '').match(/\d+(?:\.\d+)?/);
                return {
                    href: link.href, title: link.getAttribute('title') ||
                        link.querySelector('img')?.alt || link.innerText.trim(),
                    image: link.querySelector('img')?.currentSrc || '',
                    price: numeric ? Number(numeric[0]) : null,
                    category: card?.getAttribute('data-category') || undefined,
                };
            })""")
            for row in rows:
                target = urlsplit(row["href"])
                match = re.fullmatch(r"/offer/([1-9][0-9]{0,19})\.html", target.path)
                if match and target.hostname in {initial_host, "detail.1688.com", "m.1688.com"}:
                    url = f"https://detail.1688.com/offer/{match[1]}.html"
                    products.setdefault(url, {
                        "url":url, "title":row["title"], "image":row["image"],
                        "price":row.get("price"), "category":row.get("category")
                    })
        if progress := request.get("shop_progress"):
            progress(pages,len(products))
        if len(products) == previous_count:
            break
        if displayed_total is not None and len(products) >= displayed_total:
            complete = len(products) == displayed_total
            break
        next_page = page.get_by_role("button", name=SHOP_NEXT).first
        if not await next_page.count():
            next_page = page.get_by_text(SHOP_NEXT).first
        if not await next_page.is_visible() or not await next_page.is_enabled() or await next_page.get_attribute("aria-disabled") == "true":
            complete = displayed_total is None and bool(
                await page.get_by_text(re.compile(r"共[ ]*\d+[ ]*页")).count() or await next_page.count()
            )
            break
        await asyncio.sleep(request["shop_interval"])
        previous_links = [row["href"] for row in rows]
        try:
            await next_page.click(timeout=10000)
            if structured:
                continue
            await page.wait_for_function("""prior => {
                const links = [...document.querySelectorAll('a[href*="/offer/"]')].map(a => a.href);
                return links.length && links.some(url => !prior.includes(url));
            }""", arg=previous_links, timeout=12000)
        except Exception:
            break
    if not products:
        raise CollectionFailure("failed", "unsupported_page")
    return {"products": list(products.values()), "pages": pages, "complete": complete, "displayed_total": displayed_total}


async def collect(request, job_id, *, auth_dir, config_path, diagnostics_dir, executable, gate):
    sites=json.loads(Path(config_path).read_text())
    site=sites['1688']
    store=AuthSessionStore(Path(auth_dir)/'1688'/(request['session_name']+'.json'),
                           scope=f"1688:{request['session_name']}:{DEVICE}",allowed_domains=set(site['domains']))
    record=store.load_record(discard_expired=False)
    if not record:
        raise CollectionFailure('needs_login','session_missing')
    state, metadata = record
    health = SessionHealth(os.environ.get('COLLECTOR_SESSION_HEALTH_DIR', str(Path(auth_dir).parent / 'session-health')))
    observation = health.read(store.scope, metadata['version'])
    if observation:
        failure_state = {'not_logged_in': 'needs_login', 'login_required': 'needs_login', 'verification_required': 'needs_verification',
                         'access_denied': 'needs_verification'}.get(observation['state'], 'failed')
        reason = {'not_logged_in': 'session_missing', 'login_required': 'login_required',
                  'verification_required': 'challenge', 'access_denied': 'access_denied',
                  'network_error': 'network_error'}.get(observation['state'], 'session_check_failed')
        if observation['reason'] == 'page_changing':
            reason = 'page_changing'
        raise CollectionFailure(failure_state, reason)

    def report_failure(error):
        observed = None
        if error.state == 'needs_login':
            observed = 'login_required'
        elif error.state == 'needs_verification':
            observed = 'access_denied' if error.reason == 'access_denied' else 'verification_required'
        elif error.reason in {'network_error', 'timeout', 'collection_interrupted'}:
            observed = 'network_error'
        elif error.reason == 'page_changing':
            observed = 'unknown'
        if observed:
            health.report(store.scope, metadata['version'], observed, error.reason)
    cache={}
    async def allowed(host):
        if not host or not any(host==d or host.endswith('.'+d) for d in DOMAINS):return False
        if host not in cache:
            try:
                addresses=await asyncio.to_thread(socket.getaddrinfo,host,443,type=socket.SOCK_STREAM)
                cache[host]=bool(addresses) and all(ipaddress.ip_address(a[4][0]).is_global for a in addresses)
            except OSError:cache[host]=False
        return cache[host]
    async def prepare(context):
        async def route(r):
            u=urlsplit(r.request.url)
            ok=u.scheme=='https' and u.port in {None,443} and not u.username and await allowed(u.hostname)
            if r.request.is_navigation_request():
                ok=ok and (u.hostname in set(site['domains']) or (u.hostname or '').endswith('.1688.com'))
            if ok:await r.continue_()
            else:await r.abort()
        await context.page.context.route('**/*',route)
    async def handle(context):
        page=context.page
        response=getattr(context,'response',None)
        status=getattr(response,'status',getattr(response,'status_code',None))
        http_signal = classify_access(status=status)
        if http_signal['state'] == 'access_denied':
            gate.cooldown(300,'access_denied')
            raise CollectionFailure('needs_verification','access_denied',await capture(page,diagnostics_dir,'access_denied'))
        if http_signal['state'] == 'network_error':
            raise CollectionFailure('failed','network_error',await capture(page,diagnostics_dir,'network_error'))
        try:
            await page.locator('h1,meta[property="og:title"],input[type="password"],.nc-container,#baxia-dialog-content').first.wait_for(state='attached',timeout=12000)
        except Exception:pass
        raw = {} if request.get("shop_discovery") else await read_product_data(page)
        body=(await page.locator('body').inner_text())[:5000]
        signal = await inspect_access(page, site={**site, 'challenge_selectors': list(dict.fromkeys([*site.get('challenge_selectors', []), '.nc-container,#baxia-dialog-content,#nocaptcha']))}, status=status, include_password=True)
        if signal['reason'] == 'page_changing':
            raise CollectionFailure('failed', 'page_changing', await capture(page, diagnostics_dir, 'page_changing'))
        if signal['state'] in {'verification_required', 'access_denied'}:
            reason = 'challenge' if signal['state'] == 'verification_required' else 'access_denied'
            gate.cooldown(300, reason)
            raise CollectionFailure('needs_verification', reason, await capture(page, diagnostics_dir, reason))
        if signal['state'] == 'login_required':
            raise CollectionFailure('needs_login','login_required',await capture(page,diagnostics_dir,'login_required'))
        if any(text in body for text in ['该商品不存在','商品已下架','您访问的页面不存在']):
            raise CollectionFailure('failed','unsupported_page',await capture(page,diagnostics_dir,'unsupported_page'))
        if request.get("shop_discovery"):
            try:
                return await discover_shop(page, request, site)
            except CollectionFailure as error:
                if not error.diagnostic:
                    error.diagnostic = await capture(page, diagnostics_dir, error.reason)
                raise
        try:
            result = normalize(raw, request, page.url)
            try:
                urls = await asyncio.wait_for(page.evaluate(DETAIL_IMAGES), timeout=7)
                result["detail_images"] = detail_links(urls)
                if result["detail_images"]:
                    result["field_sources"]["detail_images"] = "description_dom"
                else:
                    result["warnings"].append("detail_images_unavailable")
            except Exception:
                result["warnings"].append("detail_images_unavailable")
            return result
        except CollectionFailure as error:
            error.diagnostic=await capture(page,diagnostics_dir,error.reason)
            raise
    async def on_error(context,error):
        for _ in range(10):
            original=getattr(error,'original_error',error)
            if original is error:break
            error=original
        if isinstance(error,CollectionFailure):return error
        if classify_access(status=getattr(error,'status_code',None))['state'] == 'access_denied':
            gate.cooldown(300,'access_denied')
            return CollectionFailure('needs_verification','access_denied',await capture(getattr(context,'page',None),diagnostics_dir,'access_denied'))
        return CollectionFailure('failed','network_error',await capture(getattr(context,'page',None),diagnostics_dir,'network_error'))
    try:
        result=await run_browser_job(request['url'],handle,prepare=prepare,on_error=on_error,
            options=BrowserJobOptions(executable=executable,locale='zh-CN',viewport={'width':1280,'height':720},
                storage_state=state,launch_args=('--no-sandbox',),navigation_timeout_seconds=60,handler_timeout_seconds=1750 if request.get("shop_discovery") else 90))
    except CollectionFailure as error:
        report_failure(error)
        raise
    except asyncio.CancelledError:
        report_failure(CollectionFailure('failed', 'collection_interrupted'))
        raise
    if isinstance(result,CollectionFailure):
        report_failure(result)
        raise result
    return result
