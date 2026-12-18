import asyncio
from threading import Lock, Thread
from uuid import uuid4

import httpx


async def fetch_tree(cookies, progress):
    nodes = {}
    parents = [("0", [])]
    async with httpx.AsyncClient(trust_env=False, timeout=15, cookies=cookies) as client:
        for parent, path in parents:
            if len(path) >= 12 or len(parents) > 5000:
                raise ValueError("分类树超过预期深度或数量")
            for attempt in range(3):
                try:
                    res = await client.post("https://www.dianxiaomi.com/api/choiceCategory/list.json",
                                            data={"categoryParentId": parent})
                    res.raise_for_status()
                    data = res.json()
                    break
                except (httpx.TransportError, ValueError):
                    if attempt == 2:
                        raise
                    await asyncio.sleep(2 ** attempt)
            if data.get("code") != 0 or not isinstance(data.get("data"), list):
                raise ValueError("店小秘未返回分类，请检查登录状态")
            for item in data["data"]:
                key = str(item["categoryId"])
                name = item["categoryName"].strip()
                if not key.isdecimal() or str(item["categoryParentId"]) != parent or not name or key in nodes:
                    raise ValueError("分类节点冲突")
                leaf = int(item["isLeaf"]) == 1
                nodes[key] = [parent, name, leaf]
                if not leaf:
                    parents.append((key, path + [name]))
            progress(nodes)
            await asyncio.sleep(.22)
    return nodes


class CategorySync:
    """单次全量抓取，HTTP 仅返回进度，完成后由调用方取结果。"""

    def __init__(self, store):
        self.store = store
        self.lock = Lock()
        self.state = {"state": "idle"}

    def __call__(self, start):
        with self.lock:
            if start and self.state["state"] != "running":
                self.state = {"state": "running", "count": 0, "key": uuid4().hex}
                Thread(target=self._run, daemon=True).start()
            return self.state.copy()

    def _update(self, **fields):
        with self.lock:
            self.state.update(fields)

    def _run(self):
        try:
            state = self.store.load(discard_expired=False)
            if not state:
                self._update(state="failed", message="请先登录店小秘并校验保存")
                return
            cookies = {item["name"]: item["value"] for item in state["cookies"]
                       if item["domain"].lstrip(".") in ("dianxiaomi.com", "www.dianxiaomi.com")}
            nodes = asyncio.run(fetch_tree(cookies, lambda n: self._update(count=len(n))))
            self._update(state="done", nodes=nodes)
        except Exception as exc:
            self._update(state="failed", message=f"分类同步失败（{type(exc).__name__}），检查店小秘登录或网络后重试")
