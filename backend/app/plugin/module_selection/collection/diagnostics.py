"""异常当场留证。诊断写入失败不覆盖业务错误，不保存会话凭据。"""

import asyncio
import base64
import re
import json
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.plugin.infra.crawler.snapshot import safe_url
from app.plugin.infra.crawler.state import write_private_bytes
from app.plugin.infra.crawler.diagnostics import MAX_IMAGE_BYTES, capture_page_files, write_manifest, exception_facts

CURRENT_DIAGNOSTICS: ContextVar = ContextVar("selection_diagnostics", default=None)
MAX_CASES = 24


_private_write = write_private_bytes


class DiagnosticRecorder:
    def __init__(self, root: Path, task_id: int, run_id: int, request):
        self.root = root
        self.task_id, self.run_id = int(task_id), int(run_id)
        self.request = request
        self.seen = set()

    async def capture(self, browser, *, stage, code, message, expected_asin=None, actual_asin=None, error=None):
        record = self.new_record(stage, code, message, expected_asin, actual_asin, error)
        if record is None:
            return None
        reference, metadata = record
        directory = self.root / reference
        try:
            directory.mkdir(parents=True, mode=0o700)
            directory.parent.chmod(0o700)
            directory.parent.parent.chmod(0o700)
            # 即便页面已经关闭，也先留下可定位的原因，不把快照失败变成主错误。
            _private_write(directory / "metadata.json", json.dumps(metadata, ensure_ascii=False, indent=2).encode())
            try:
                async with asyncio.timeout(8):
                    await self._page_files(browser, directory, metadata)
            except Exception as failure:
                metadata["capture_errors"].append(type(failure).__name__)
            _private_write(directory / "metadata.json", json.dumps(metadata, ensure_ascii=False, indent=2).encode())
            reason = (
                f"# 采集异常现场\n\n任务：{self.task_id}；批次：{self.run_id}\n\n"
                f"北京时间：{metadata['captured_at_beijing']}\n\n阶段：{stage}；错误代码：{code}\n"
                f"错误提示：{message}\n\n关键词：{self.request.keyword}\n\n"
                f"请求地址：{metadata.get('requested_url')}\n\n最终地址：{metadata.get('url')}\n\n"
                f"期望 ASIN：{expected_asin}；实际 ASIN：{actual_asin}\n\n"
                f"现场保存问题：{', '.join(metadata['capture_errors']) or '无'}\n\n"
                "以上是当场观测与原错误提示，尚未核实的根因不在此推定。HTML 已去除会话材料并禁止网络／脚本执行。\n"
            )
            _private_write(directory / "reason.md", reason.encode())
            write_manifest(directory)
            return reference
        except Exception as failure:
            print(f"异常快照未完整保存：{type(failure).__name__}；原采集错误保留", flush=True)
            return None

    def new_record(self, stage, code, message, expected_asin, actual_asin, error, *, prefix=""):
        key = (stage, code, expected_asin, actual_asin)
        if key in self.seen or len(self.seen) >= MAX_CASES:
            return None
        self.seen.add(key)
        now = datetime.now(UTC)
        reference = f"task-{self.task_id}/run-{self.run_id}/{prefix}{now:%Y%m%dT%H%M%S}-{uuid4().hex[:12]}"
        return reference, {
            "format_version": 1, "diagnostic_ref": reference, "task_id": self.task_id, "run_id": self.run_id,
            "captured_at": now.isoformat(), "captured_at_beijing": now.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
            "stage": stage, "code": code, "message": message,
            "keyword": self.request.keyword, "postal_code": self.request.postal_code,
            "expected_asin": expected_asin, "actual_asin": actual_asin,
            "exception_type": type(error).__name__ if error else None, "capture_errors": [],
            **exception_facts(error),
        }

    async def _page_files(self, browser, directory, metadata):
        await capture_page_files(browser, directory, metadata)
        navigation = getattr(browser, 'navigation_info', {})
        if isinstance(navigation, dict) and navigation.get('interaction_stage') in {
            'open_delivery', 'fill_postal_code', 'apply_postal_code', 'verify_delivery_header'
        }:
            metadata['interaction_stage'] = navigation['interaction_stage']
        # Business-specific identifiers remain in the selection adapter.
        if browser is not None:
            try:
                observed = await browser.evaluate("[...document.querySelectorAll('input[id=ASIN],input[name=ASIN]')].map(e=>e.value).filter(v=>/^[A-Z0-9]{10}$/.test(v))")
                if isinstance(observed, list):
                    metadata['observed_asins'] = observed
            except Exception:
                pass


def read_archive(root, task_id, run_id):
    batch = root / f"task-{task_id}" / f"run-{run_id}"
    if not batch.is_dir() or not batch.resolve().is_relative_to(root):
        return None
    for case in sorted(batch.iterdir(), reverse=True):
        if not re.fullmatch(r"[0-9]{8}T[0-9]{6}-[a-f0-9]{12}", case.name) or case.is_symlink():
            continue
        try:
            metadata_file = case / "metadata.json"
            if metadata_file.is_symlink() or metadata_file.stat().st_size > 65536:
                continue
            metadata = json.loads(metadata_file.read_text(encoding="utf8"))
        except (OSError, ValueError):
            continue
        if metadata.get("code") != "navigation_timeout":
            continue
        reference = f"task-{task_id}/run-{run_id}/{case.name}"
        image_file = case / "page.png"
        image = None
        try:
            if not image_file.is_symlink() and image_file.stat().st_size <= MAX_IMAGE_BYTES:
                image = base64.b64encode(image_file.read_bytes()).decode("ascii")
        except OSError:
            pass
        return {"reference": reference, "stage": metadata.get("stage"),
                "captured_at": metadata.get("captured_at"), "image": image}
    return None


async def capture_failure(browser, **details):
    recorder = CURRENT_DIAGNOSTICS.get()
    return await recorder.capture(browser, **details) if recorder else None
