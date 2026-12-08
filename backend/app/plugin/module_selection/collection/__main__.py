"""运行方式见选品采集设计文档。"""

import argparse
import asyncio
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx

from .browser import EdgeBrowser
from .schema import CollectionIssue, CollectionRequest, CollectionResult
from .service import collect


async def run(args) -> int:
    for name in ("httpx", "httpcore", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)
    request = CollectionRequest(
        keyword=args.keyword,
        postal_code=args.postal_code,
        max_pages=args.pages,
        max_products=args.limit,
        interval_seconds=args.interval,
    )
    try:
        async with EdgeBrowser(executable=args.browser) as browser:
            result = await collect(request, browser)
    except (RuntimeError, OSError, TimeoutError, httpx.HTTPError) as error:
        result = CollectionResult(
            request=request,
            issues=[
                CollectionIssue(
                    stage="browser",
                    code="browser_failed",
                    message=str(error),
                )
            ],
        )
    result.finished_at = result.finished_at or datetime.now(UTC)
    output = Path(args.output_dir) / f"{uuid4().hex}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".tmp")
    try:
        temporary.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"状态 {result.status}，商品 {len(result.products)}，结果 {output}")
    for issue in result.issues:
        print(f"{issue.stage} / {issue.code} / {issue.message}")
    return 0 if result.status == "completed" else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Amazon 美国站小规模商品采集")
    parser.add_argument("--keyword", required=True)
    parser.add_argument("--postal-code", default="10001")
    parser.add_argument("--pages", type=int, default=2)
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--interval", type=float, default=3)
    parser.add_argument("--browser")
    parser.add_argument("--output-dir", default="static/upload/selection")
    raise SystemExit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
