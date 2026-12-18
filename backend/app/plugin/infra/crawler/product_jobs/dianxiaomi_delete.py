"""只读核对速卖通全托管目标店铺。"""
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from time import monotonic

ORIGIN = "https://www.dianxiaomi.com/api/"
ONLINE = "ONLINE,PENDING_LAUNCH,OFFLINE,PENDING_APPROVAL,VIOLATION_QC_FAILED"
LISTS = [
    ("draft", "", "采集箱"),
    ("offline", "waitPublish", "待发布"),
    ("offline", "publishing", "发布中"),
    ("online", "", "在线产品"),
]


class ListRequestError(ValueError):
    """Safe error detail from a read-only list request."""


def request_json(page, path, form, report=None):
    for attempt in range(1, 3):
        start = monotonic()
        result = page.evaluate("""async ([url, form]) => {
            let response;
            try {
                response = await fetch(url, {method: form ? 'POST' : 'GET', cache: 'no-store',
                    redirect: 'manual', signal: AbortSignal.timeout(8000),
                    body: form ? new URLSearchParams(form) : undefined});
                if (response.type === 'opaqueredirect') return {error: 'Redirect'};
                if (!response.ok) return {status: response.status};
                return {status: response.status, body: await response.json()};
            } catch(error) {
                return {status: response?.status, error: error.name};
            }
        }""", [ORIGIN + path, form])
        status, error = result.get("status"), result.get("error")
        detail = f"HTTP {status}" if isinstance(status, int) else "无 HTTP 响应"
        if error:
            detail += f"，{error}"
        if report:
            report(path, form, attempt, detail, monotonic() - start)
        if "body" in result:
            return result["body"]
        transient = error in ("TimeoutError", "AbortError", "TypeError") or (
            isinstance(status, int) and (status in (408, 429) or status >= 500)
        )
        if attempt == 2 or not transient:
            raise ListRequestError(f"第 {attempt} 次请求返回 {detail}")
        logging.getLogger(__name__).warning("店小秘只读列表查询失败，重试一次：%s", detail)


def read_rows(client, shop, state, sub, deadline):
    seen = set()
    number, total = 1, None
    while True:
        if monotonic() >= deadline:
            raise TimeoutError()
        form = dict(sortName=2, pageNo=number, pageSize=50, total=0, searchType=2, searchValue="",
                    productSearchType=1, shopId=shop, dxmState=state, dxmOfflineState=sub,
                    fullCid="", sortValue=2, productType="")
        if state == "online":
            form["productStatus"] = ONLINE
        body = client("choiceProduct/pageList.json", form)
        data = body["data"]
        param, page = data["productParam"], data["page"]
        rows = page["list"]
        if total is None:
            total = page["totalSize"]
        if (body["code"] != 0 or data["emailVerify"] or param["shopId"] != shop
                or param["dxmState"] != state or param["dxmOfflineState"] != sub
                or (state == "online" and param["productStatus"] != ONLINE)
                or page["pageNo"] != number or page["totalSize"] != total or total < 0
                or page["pageSize"] != 50 or page["totalPage"] != max(1, (total + 49) // 50)
                or not isinstance(rows, list) or len(rows) != min(50, total - len(seen))):
            raise ValueError()
        for row in rows:
            identifier = row["idStr"]
            if (not identifier or identifier in seen or row["shopId"] != shop or row["dxmState"] != state
                    or (sub and row["dxmOfflineState"] != sub)):
                raise ValueError()
            seen.add(identifier)
            yield row
        if len(seen) == total:
            return
        number += 1


def check(client, targets, *, collection=False):
    deadline = monotonic() + 42
    stage = "店小秘登录状态"
    try:
        body = client("userIn.json", None)
        if body["code"] != 0:
            raise ValueError()
        shops = body["data"]["shopMap"].values()
        blocked = {}
        found = {}
        for name in sorted({key[2] for key in targets}):
            stage = f"目标店铺 {name}"
            shop, = [s["id"] for s in shops if s["platform"] == "aliChoice" and s["name"] == name]
            if not isinstance(shop, int) or shop <= 0:
                raise ValueError()
            for state, sub, label in LISTS:
                stage = f"{name} · {label}"
                for row in read_rows(client, shop, state, sub, deadline):
                    source = re.search(r"/offer/(\d+)(?:\.html|[/?#]|$)", row["sourceUrl"] or "")
                    codes = {str(v["skuCode"]).strip().casefold() for v in row["variationList"] or [] if v["skuCode"]}
                    for key, (records, skus) in targets.items():
                        if key[2] != name:
                            continue
                        matched = (row["idStr"] in records
                                   or (source and source[1] == key[0].split("/")[-1].split(".")[0])
                                   or (codes & skus and (not collection or not source)))
                        if matched:
                            blocked[key] = "已下架" if row.get("productStatus") == "OFFLINE" else label
                            found.setdefault(key, {}).setdefault(label, set()).add(row["idStr"])
                        elif not source and not (codes and skus) and (
                            not urlsplit(row["sourceUrl"] or "").hostname
                            or "1688.com" in row["sourceUrl"]
                        ):
                            blocked.setdefault(key, label + "存在无法核实来源的商品")
        if monotonic() >= deadline:
            raise TimeoutError()
        if not collection:
            return blocked
        outcome = {}
        for key in targets:
            matches = found.get(key, {})
            for label in ("在线产品", "发布中", "待发布", "采集箱"):
                ids = matches.get(label)
                if ids:
                    if len(ids) == 1:
                        outcome[key] = (label, next(iter(ids)))
                    elif label in ("在线产品", "发布中"):
                        outcome[key] = (label, None)
                    else:
                        outcome[key] = ("待核实", f"{label}匹配到多条记录")
                    break
            else:
                outcome[key] = ("待核实", blocked[key]) if key in blocked else ("不存在", None)
        return outcome
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ListRequestError) else type(exc).__name__
        raise ValueError(f"{stage} 核实失败（{detail}），请检查登录、网络或列表完整性") from None


def verify(targets, auth_dir, executable=None, *, collection=False, diagnostics=None):
    from playwright.sync_api import Error, sync_playwright

    try:
        with sync_playwright() as pw:
            return _verify_browser(pw, targets, auth_dir, (executable or "").strip() or None,
                                   collection=collection, diagnostics=diagnostics)
    except Error as exc:
        raise ValueError(f"Collector 核实浏览器启动或初始化失败（{type(exc).__name__}），请检查浏览器路径和运行权限") from None


def _verify_browser(pw, targets, auth_dir, executable, *, collection=False, diagnostics=None):
    from .dianxiaomi_page import session_store

    state = session_store(auth_dir).load(discard_expired=False)
    if not state:
        raise ValueError("请重新登录店小秘")
    browser = pw.chromium.launch(executable_path=executable, args=["--no-sandbox", "--no-proxy-server"])
    page = browser.new_page(storage_state=state)
    page.route(ORIGIN + "local-check", lambda route: route.fulfill(content_type="text/html", body="<html></html>"))
    page.goto(ORIGIN + "local-check")

    trace = []

    def report(path, form, attempt, detail, elapsed):
        form = form or {}
        label = next((label for state, sub, label in LISTS
                      if (state, sub) == (form.get("dxmState"), form.get("dxmOfflineState"))), "登录状态")
        trace.append(f"{label}（{path}，第 {form.get('pageNo', 1)} 页，第 {attempt} 次）  {detail}  {elapsed:.2f} 秒")

    def client(path, form):
        return request_json(page, path, form, report if diagnostics else None)

    try:
        return check(client, targets, collection=collection)
    except ValueError as exc:
        if diagnostics:
            capture_diagnostic(page, diagnostics, str(exc), trace)
        raise
    finally:
        browser.close()


def capture_diagnostic(page, directory, message, trace):
    """Render sanitized request metadata in the browser that made the list queries."""
    from uuid import uuid4

    configured = os.getenv("COLLECTOR_DIANXIAOMI_ERROR_SCREENSHOTS_DIR", "").strip()
    if not configured or not Path(directory).resolve().is_relative_to(Path(configured).resolve()):
        return
    try:
        root = Path(directory)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        page.set_content('<meta charset="utf-8"><pre style="font: 20px/1.6 sans-serif; padding: 24px"></pre>')
        page.locator("pre").evaluate("(element, text) => element.textContent = text",
                                     "\n".join(["采集前核实 · 接口诊断（只读）", "", message, "", *trace]))
        screenshot = page.screenshot(type="jpeg", quality=80, timeout=3000, full_page=True)
        with open(root / f"采集前核实-{uuid4().hex[:12]}-接口诊断.jpg", "xb",
                  opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
            file.write(screenshot)
    except Exception as exc:
        logging.getLogger(__name__).warning("店小秘核实诊断截图写入失败（%s）", type(exc).__name__)
