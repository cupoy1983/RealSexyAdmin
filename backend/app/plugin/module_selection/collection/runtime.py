"""选品执行策略：将通用浏览器机制绑定到当前任务的市场与条件。"""

from contextvars import ContextVar

CURRENT_GATE = ContextVar("selection_traffic_gate", default=None)
CURRENT_SESSION = ContextVar("selection_guest_session", default=None)
CURRENT_ASSISTANCE = ContextVar("selection_human_assistance", default=None)
CURRENT_CHECKPOINT = ContextVar("selection_batch_checkpoint", default=None)
NAVIGATION_COOLDOWN_SECONDS = 300


async def pace(interval=0):
    gate = CURRENT_GATE.get()
    if gate is not None:
        await gate.navigate(interval)


def cooldown_result(gate, result):
    if gate is None:
        return
    restricted = {"captcha", "human_verification", "access_denied", "http_401", "http_403", "http_429", "http_503"}
    local_assistance = (result.assistance_requested and not result.assistance_resolved
                        and result.assistance_outcome in {"timeout", "local_error", "stopped"})
    platform_limits = [issue for issue in result.issues if issue.code in restricted and not (
        local_assistance and issue.code in {"captcha", "human_verification"}
    )]
    if platform_limits:
        # Count restricted batches, rather than individual issues in one batch.
        # The state is persisted by TrafficGate.cooldown; no shared mechanism changes.
        previous = gate.state.get("restriction_streak", 0)
        previous = previous if type(previous) is int and previous >= 0 else 0
        streak = min(previous + 1, 6)
        gate.state["restriction_streak"] = streak
        delay = min(1800, 60 * 2 ** (streak - 1))
        retry_after = max(issue.retry_after_seconds or 0 for issue in platform_limits)
        gate.cooldown(max(delay, retry_after), platform_limits[0].code)
    elif result.status == "completed" and not result.issues:
        gate.state["restriction_streak"] = 0
        gate.cooldown(0, gate.state.get("reason") or "completed")
    elif not local_assistance:
        for issue in result.issues:
            if issue.code in {
                "browser_failed", "navigation_failed", "navigation_timeout", "navigation_network_error",
                "collection_failed", "browser_closed", "page_crashed",
            }:
                gate.cooldown(NAVIGATION_COOLDOWN_SECONDS, issue.code)
