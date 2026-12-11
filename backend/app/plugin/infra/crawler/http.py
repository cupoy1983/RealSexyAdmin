"""HTTP 冷却提示解析，不保留原响应头。"""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

MAX_RETRY_AFTER_SECONDS = 86400
MAX_VERIFICATION_RETRY_AFTER_SECONDS = 2**31 - 1


def retry_after_seconds(value, now=None, *, limit=MAX_RETRY_AFTER_SECONDS):
    if not isinstance(value, str) or len(value) > 100:
        return None
    try:
        seconds = int(value) if value.strip().isdigit() else int((parsedate_to_datetime(value).astimezone(UTC) - (now or datetime.now(UTC))).total_seconds())
        return max(0, min(limit, seconds))
    except (ValueError, TypeError, OverflowError):
        return None
