"""定期通知・Bot・共有 HTTP client の許可項目だけから診断を作る."""

import logging

import requests

_DISCORD_HTTP_EXCEPTIONS: tuple[type[Exception], ...]
try:
    import discord

    _DISCORD_HTTP_EXCEPTIONS = (discord.HTTPException,)
except ImportError:
    _DISCORD_HTTP_EXCEPTIONS = ()

_ALLOWED_PROVIDERS = {"oura", "discord", "notification", "bot"}
_ALLOWED_OPERATIONS = {
    "request",
    "send",
    "morning",
    "noon",
    "night",
    "weekly",
    "stress",
    "error_notice",
    "sleep",
    "readiness",
    "activity",
    "steps",
    "temperature",
    "workout",
    "report",
    "advice",
    "week",
    "month",
    "graph",
    "settings",
    "goal",
    "bedtime_reminder",
    "goal_notification",
    "scheduler",
    "natural_language",
}


class OuraAuthError(RuntimeError):
    """Oura OAuth トークン更新失敗を表す例外."""


class OuraCredentialsError(ValueError):
    """Oura 認証情報の不足を表す例外."""


def suppress_http_debug_logs() -> None:
    """requests の低層 DEBUG ログに URL/headers を出さない."""
    logging.getLogger("urllib3.connectionpool").setLevel(logging.CRITICAL)


def safe_diagnostic(
    error: Exception | None = None,
    *,
    provider: str,
    operation: str,
    status: int | None = None,
    attempt: int | None = None,
) -> str:
    """原文・repr・chain・body を読まず、固定分類と検証済み整数だけ返す."""
    provider = provider if provider in _ALLOWED_PROVIDERS else "unknown"
    operation = operation if operation in _ALLOWED_OPERATIONS else "unknown"
    category = "unexpected"
    if isinstance(error, (OuraAuthError, OuraCredentialsError)):
        category = "auth"
    elif isinstance(error, requests.Timeout):
        category = "timeout"
    elif isinstance(
        error, (requests.exceptions.InvalidURL, requests.exceptions.MissingSchema, requests.exceptions.InvalidSchema)
    ):
        category = "invalid_url"
    elif isinstance(error, requests.HTTPError):
        category = "http"
        if error.response is not None:
            status = error.response.status_code
    elif isinstance(error, requests.RequestException):
        category = "request"
    elif _DISCORD_HTTP_EXCEPTIONS and isinstance(error, _DISCORD_HTTP_EXCEPTIONS):
        category = "http"
        raw_status = getattr(error, "status", None)
        if type(raw_status) is int:
            status = raw_status
    elif error is None and status is not None:
        category = "http"
    fields = [f"provider={provider}", f"operation={operation}", f"error={category}"]
    if type(status) is int and 100 <= status <= 599:
        fields.append(f"status={status}")
    if type(attempt) is int and attempt > 0:
        fields.append(f"attempt={attempt}")
    return " ".join(fields)


def format_bot_error_reply(error: Exception, operation: str) -> tuple[str, str]:
    """Bot 応答用に安全な診断文字列とユーザー向けエラーメッセージを組み立てる."""
    diagnostic = safe_diagnostic(error, provider="bot", operation=operation)
    if isinstance(error, (OuraAuthError, OuraCredentialsError)):
        reply = f":x: Oura の認証に失敗しました。再認可が必要な可能性があります ({diagnostic})"
    else:
        reply = f":x: エラーが発生しました ({diagnostic})"
    return diagnostic, reply
