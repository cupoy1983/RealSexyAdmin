"""Redis 协调状态；无 SQL 表，不触发业务库迁移。"""

from typing import Literal

SessionState = Literal["unknown", "not_logged_in", "valid", "login_required", "verification_required", "network_error"]
SessionReason = Literal["not_checked", "verified", "no_saved_state", "login_redirect", "challenge", "verification_failed", "network_failed", "unrecognized_page", "window_busy", "manual_login"]
