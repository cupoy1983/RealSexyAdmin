"""Checkpoint evidence while the current batch still owns the browser slot."""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .schema import CollectionResult


def amazon_page(value):
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.hostname not in {"amazon.com", "www.amazon.com"}
                or url.username or url.password or url.port not in {None, 443}):
            raise ValueError()
        fields = {"k", "page", "language", "currency", "rh"}
        query = urlencode([(key, field) for key, field in parse_qsl(url.query) if key in fields])
        return urlunsplit(("https", url.hostname, url.path, query, ""))
    except (TypeError, ValueError):
        return None


class DispatchProgress:
    def __init__(self, store, batch, request):
        self.store, self.batch = store, batch
        self.data = dict(batch.get("progress") or {})
        self.next_page = self.data.get("next_page", request.start_page)
        self.search_done = self.data.get("search_done", False)
        self.state = batch.get("state", "running")
        if self.state == "cooldown":
            self.state = "running"
            self.data.pop("verification", None)
        elif self.state == "reopening":
            self.state = "reopening_active"

    def load(self, request):
        raw = self.data.get("partial_result")
        if raw is None:
            return CollectionResult(request=request)
        result = CollectionResult.model_validate(raw)
        if result.request != request:
            raise ValueError("批次检查点的采集条件不一致")
        return result.model_copy(update={"issues": [], "status": "failed", "finished_at": None})

    def update(self, state, *, ready_at=0):
        self.store.checkpoint(self.batch["run_id"], self.batch["generation"], state, self.data, ready_at=ready_at)
        self.state = state

    def save(self, result, *, search_done, next_page=None):
        self.search_done = search_done
        if next_page is not None:
            self.next_page = next_page
        self.data.update(partial_result=result.model_dump(mode="json"), search_done=self.search_done, next_page=self.next_page)
        self.update("running")

    def record_blocked_page(self, browser):
        navigation = getattr(browser, "navigation_info", {})
        page = getattr(browser, "page", None)
        self.data["blocked_url"] = amazon_page(navigation.get("requested_url")) or amazon_page(getattr(page, "url", None))

    @property
    def reopen(self):
        return self.data.get("verification") if self.state == "reopening_active" else None
