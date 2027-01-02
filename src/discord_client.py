"""Discord Webhook Client"""

import logging
import math
import time
from typing import Any, Optional

import requests

from diagnostics import safe_diagnostic, suppress_http_debug_logs

logger = logging.getLogger(__name__)

# Discord Webhook ペイロード・Embed 上限
MAX_CONTENT_LENGTH = 2000
MAX_TITLE_LENGTH = 256
MAX_DESCRIPTION_LENGTH = 4096
MAX_FIELDS = 25
MAX_FIELD_NAME_LENGTH = 256
MAX_FIELD_VALUE_LENGTH = 1024
MAX_FOOTER_LENGTH = 2048
MAX_EMBEDS_PER_MESSAGE = 10
MAX_EMBED_TOTAL_CHARS = 6000


def _truncate(text: str, limit: int) -> str:
    """文字数上限を超える場合のみ末尾を省略記号で切り詰める"""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _embed_char_count(embed: dict[str, Any]) -> int:
    """Discord 仕様に基づく単一 Embed の合計文字数を計算する"""
    total = 0
    for key in ("title", "description"):
        val = embed.get(key)
        if isinstance(val, str):
            total += len(val)
    footer = embed.get("footer")
    if isinstance(footer, dict) and isinstance(footer.get("text"), str):
        total += len(footer["text"])
    author = embed.get("author")
    if isinstance(author, dict) and isinstance(author.get("name"), str):
        total += len(author["name"])
    fields = embed.get("fields")
    if isinstance(fields, list):
        for field in fields:
            if isinstance(field, dict):
                if isinstance(field.get("name"), str):
                    total += len(field["name"])
                if isinstance(field.get("value"), str):
                    total += len(field["value"])
    return total


def _sanitize_embed(embed: dict[str, Any]) -> dict[str, Any]:
    """上限内の Embed は同一構造のまま維持しつつ、超過項目のみ Discord 上限内に収める"""
    sanitized: dict[str, Any] = dict(embed)

    if "title" in sanitized and isinstance(sanitized["title"], str):
        sanitized["title"] = _truncate(sanitized["title"], MAX_TITLE_LENGTH)

    if "description" in sanitized and isinstance(sanitized["description"], str):
        sanitized["description"] = _truncate(sanitized["description"], MAX_DESCRIPTION_LENGTH)

    if "footer" in sanitized and isinstance(sanitized["footer"], dict):
        footer_copy = dict(sanitized["footer"])
        if isinstance(footer_copy.get("text"), str):
            footer_copy["text"] = _truncate(footer_copy["text"], MAX_FOOTER_LENGTH)
        sanitized["footer"] = footer_copy

    if "fields" in sanitized and isinstance(sanitized["fields"], list):
        cleaned_fields: list[dict[str, Any]] = []
        for field in sanitized["fields"][:MAX_FIELDS]:
            if not isinstance(field, dict):
                continue
            field_copy = dict(field)
            raw_name = field_copy.get("name", "")
            name_str = raw_name if isinstance(raw_name, str) else str(raw_name)
            field_copy["name"] = _truncate(name_str, MAX_FIELD_NAME_LENGTH) if name_str else "-"

            raw_value = field_copy.get("value", "")
            value_str = raw_value if isinstance(raw_value, str) else str(raw_value)
            field_copy["value"] = _truncate(value_str, MAX_FIELD_VALUE_LENGTH) if value_str else "-"
            cleaned_fields.append(field_copy)
        sanitized["fields"] = cleaned_fields

    # 単一 Embed が 6000 文字を超える場合は description → fields → footer の順で縮小する
    overflow = _embed_char_count(sanitized) - MAX_EMBED_TOTAL_CHARS
    if overflow > 0 and isinstance(sanitized.get("description"), str):
        desc = sanitized["description"]
        new_len = max(0, len(desc) - overflow)
        sanitized["description"] = _truncate(desc, new_len)
        overflow = _embed_char_count(sanitized) - MAX_EMBED_TOTAL_CHARS

    if overflow > 0 and isinstance(sanitized.get("fields"), list):
        fields_list: list[dict[str, Any]] = sanitized["fields"]
        while overflow > 0 and fields_list:
            last = fields_list[-1]
            val = last.get("value", "")
            name_len = len(last.get("name", ""))
            if len(val) > 1 and overflow < len(val):
                last["value"] = _truncate(val, max(1, len(val) - overflow))
            else:
                fields_list.pop()
                overflow -= len(val) + name_len
                continue
            overflow = _embed_char_count(sanitized) - MAX_EMBED_TOTAL_CHARS

    if overflow > 0 and isinstance(sanitized.get("footer"), dict) and isinstance(sanitized["footer"].get("text"), str):
        footer_text = sanitized["footer"]["text"]
        sanitized["footer"]["text"] = _truncate(footer_text, max(0, len(footer_text) - overflow))

    return sanitized


def _parse_429_retry_after(response: requests.Response) -> Optional[float]:
    """Discord 429 応答の JSON retry_after または Retry-After ヘッダから正の有限秒数を取得する"""
    try:
        data = response.json()
        raw = data.get("retry_after") if isinstance(data, dict) else None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            seconds = float(raw)
            if math.isfinite(seconds) and seconds > 0:
                return seconds
    except (ValueError, KeyError, TypeError):
        pass

    headers = getattr(response, "headers", None)
    raw_header = headers.get("Retry-After") if headers and hasattr(headers, "get") else None
    if isinstance(raw_header, str):
        stripped = raw_header.strip()
        if stripped:
            try:
                seconds = float(stripped)
                if math.isfinite(seconds) and seconds > 0:
                    return seconds
            except ValueError:
                pass
    return None


class DiscordClient:
    """Discord Webhook クライアント"""

    RETRY_STATUS_CODES = {429, 500, 502, 503, 504}

    def __init__(
        self,
        webhook_url: str,
        timeout: float = 10.0,
        max_retries: int = 3,
        retry_backoff: float = 1.0,
        max_retry_wait: float = 30.0,
        total_retry_wait_budget: float = 60.0,
    ):
        if max_retries < 1:
            raise ValueError("max_retries must be >= 1")
        suppress_http_debug_logs()
        self.webhook_url = webhook_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.max_retry_wait = max_retry_wait
        self.total_retry_wait_budget = total_retry_wait_budget

    def _post(
        self,
        payload: dict[str, Any],
        *,
        _wait_budget: Optional[list[float]] = None,
    ) -> Optional[requests.Response]:
        """WebhookへのPOSTを実行（待機予算付きリトライ）"""
        post_waited = 0.0
        for attempt in range(1, self.max_retries + 1):
            try:
                response = requests.post(
                    self.webhook_url,
                    json=payload,
                    timeout=self.timeout,
                )
                if response.status_code in self.RETRY_STATUS_CODES and attempt < self.max_retries:
                    if response.status_code == 429:
                        retry_after = _parse_429_retry_after(response)
                        wait_seconds = retry_after if retry_after is not None else self.retry_backoff * attempt
                    else:
                        wait_seconds = self.retry_backoff * attempt

                    post_remaining = self.max_retry_wait - post_waited
                    total_remaining = _wait_budget[0] if _wait_budget is not None else self.total_retry_wait_budget
                    if wait_seconds <= min(post_remaining, total_remaining):
                        post_waited += wait_seconds
                        if _wait_budget is not None:
                            _wait_budget[0] -= wait_seconds
                        time.sleep(wait_seconds)
                        continue

                if response.status_code != 204:
                    logger.warning(
                        "%s",
                        safe_diagnostic(
                            provider="discord",
                            operation="send",
                            status=response.status_code,
                            attempt=attempt,
                        ),
                    )
                return response
            except requests.RequestException as exc:
                if attempt < self.max_retries:
                    wait_seconds = self.retry_backoff * attempt
                    post_remaining = self.max_retry_wait - post_waited
                    total_remaining = _wait_budget[0] if _wait_budget is not None else self.total_retry_wait_budget
                    if wait_seconds <= min(post_remaining, total_remaining):
                        post_waited += wait_seconds
                        if _wait_budget is not None:
                            _wait_budget[0] -= wait_seconds
                        time.sleep(wait_seconds)
                        continue
                logger.warning("%s", safe_diagnostic(exc, provider="discord", operation="send", attempt=attempt))
                return None
        return None

    def send_message(
        self,
        content: str,
        username: Optional[str] = "Oura Ring Bot",
        avatar_url: Optional[str] = None,
    ) -> bool:
        """テキストメッセージを送信"""
        payload: dict[str, Any] = {
            "content": _truncate(content, MAX_CONTENT_LENGTH),
            "username": username,
        }

        if avatar_url:
            payload["avatar_url"] = avatar_url

        response = self._post(payload)
        return response is not None and response.status_code == 204

    def send_embed(
        self,
        title: str,
        description: str,
        color: int = 0x7289DA,
        fields: Optional[list] = None,
        username: Optional[str] = "Oura Ring Bot",
        footer: Optional[str] = None,
    ) -> bool:
        """Embed形式のメッセージを送信"""
        embed: dict[str, Any] = {
            "title": title,
            "description": description,
            "color": color,
        }

        if fields:
            embed["fields"] = fields

        if footer:
            embed["footer"] = {"text": footer}

        payload: dict[str, Any] = {
            "username": username,
            "embeds": [_sanitize_embed(embed)],
        }

        response = self._post(payload)
        return response is not None and response.status_code == 204

    def send_health_report(
        self,
        title: str,
        sections: list[dict],
        color: int = 0x00D4AA,
    ) -> bool:
        """健康レポート用の複数Embedを送信"""
        safe_title = _truncate(title, MAX_CONTENT_LENGTH)
        if not sections:
            payload: dict[str, Any] = {
                "username": "Oura Ring Bot",
                "content": safe_title,
            }
            response = self._post(payload)
            return response is not None and response.status_code == 204

        def build_embed(section: dict) -> dict[str, Any]:
            embed: dict[str, Any] = {
                "title": section.get("title", ""),
                "description": section.get("description", ""),
                "color": section.get("color", color),
            }

            if section.get("fields"):
                embed["fields"] = section["fields"]

            return _sanitize_embed(embed)

        # 10 Embed 上限と合計 6000 文字上限の両方を満たすようにバッチ分割
        batches: list[list[dict[str, Any]]] = []
        current_batch: list[dict[str, Any]] = []
        current_chars = 0
        for section in sections:
            embed = build_embed(section)
            embed_chars = _embed_char_count(embed)
            if current_batch and (
                len(current_batch) >= MAX_EMBEDS_PER_MESSAGE or current_chars + embed_chars > MAX_EMBED_TOTAL_CHARS
            ):
                batches.append(current_batch)
                current_batch = []
                current_chars = 0
            current_batch.append(embed)
            current_chars += embed_chars
        if current_batch:
            batches.append(current_batch)

        budget = [self.total_retry_wait_budget]
        success = True
        for batch_index, embeds in enumerate(batches):
            batch_payload: dict[str, Any] = {
                "username": "Oura Ring Bot",
                "embeds": embeds,
            }
            if batch_index == 0:
                batch_payload["content"] = safe_title

            response = self._post(batch_payload, _wait_budget=budget)
            if response is None or response.status_code != 204:
                success = False
                break

        return success
