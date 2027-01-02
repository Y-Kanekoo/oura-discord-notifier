"""Oura Ring API Client"""

import logging
import math
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import requests

from diagnostics import safe_diagnostic, suppress_http_debug_logs
from oura_auth import USER_AGENT, TokenResolver

logger = logging.getLogger(__name__)
JST = ZoneInfo("Asia/Tokyo")


def _jst_today() -> date:
    """JST 基準の今日の日付を返す"""
    return datetime.now(JST).date()


def _parse_retry_after_header(headers: Any) -> Optional[float]:
    """Retry-After ヘッダが正の有限数値文字列の場合のみ秒数を返す"""
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After")
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def _valid_day(item: dict[str, Any]) -> Optional[str]:
    """day フィールドが非空文字列の場合のみ返す"""
    day = item.get("day")
    return day if isinstance(day, str) and day else None


class OuraClient:
    """Oura API v2 クライアント"""

    BASE_URL = "https://api.ouraring.com/v2/usercollection"
    RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
    RETRY_AFTER_STATUS_CODES = {429, 503}
    MAX_PAGES = 20

    def __init__(
        self,
        access_token: str,
        timeout: float = 10.0,
        max_retries: int = 3,
        retry_backoff: float = 1.0,
        token_resolver: Optional[TokenResolver] = None,
        max_retry_wait: float = 20.0,
        total_retry_wait_budget: Optional[float] = None,
    ):
        if max_retries < 1:
            raise ValueError("max_retries must be >= 1")
        suppress_http_debug_logs()
        self._auth_lock = threading.RLock()
        self._budget_lock = threading.Lock()
        self.access_token = access_token
        self.headers = {"Authorization": f"Bearer {access_token}", "User-Agent": USER_AGENT}
        self.token_resolver = token_resolver
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.max_retry_wait = max_retry_wait
        self.total_retry_wait_budget = total_retry_wait_budget
        self._total_retry_waited = 0.0

    def _current_headers(self) -> tuple[str, dict[str, str]]:
        """現在のトークンとリクエストヘッダのスナップショットを返す"""
        with self._auth_lock:
            return self.access_token, dict(self.headers)

    def _consume_retry_wait(self, wait_seconds: float, request_waited: float) -> Optional[float]:
        """リトライ待機時間が予算内なら計上して累計待機時間を返し、超過時は None を返す"""
        if wait_seconds > self.max_retry_wait - request_waited:
            return None
        if self.total_retry_wait_budget is not None:
            with self._budget_lock:
                if wait_seconds > self.total_retry_wait_budget - self._total_retry_waited:
                    return None
                self._total_retry_waited += wait_seconds
        return request_waited + wait_seconds

    def _request(self, url: str, params: Optional[dict] = None) -> dict:
        """APIリクエストを実行（リトライ付き）"""
        refreshed = False
        attempt = 1
        request_waited = 0.0
        while attempt <= self.max_retries:
            used_token, request_headers = self._current_headers()
            budget_exceeded_response: Optional[requests.Response] = None
            try:
                response = requests.get(
                    url,
                    headers=request_headers,
                    params=params,
                    timeout=self.timeout,
                )
                if (
                    response.status_code == 401
                    and self.token_resolver
                    and self.token_resolver.oauth_ready
                    and not refreshed
                ):
                    new_token = self.token_resolver.refresh_for_401(used_token)
                    with self._auth_lock:
                        self.access_token = new_token
                        self.headers["Authorization"] = f"Bearer {new_token}"
                    refreshed = True
                    continue
                if response.status_code in self.RETRY_STATUS_CODES and attempt < self.max_retries:
                    retry_after = (
                        _parse_retry_after_header(response.headers)
                        if response.status_code in self.RETRY_AFTER_STATUS_CODES
                        else None
                    )
                    wait_seconds = retry_after if retry_after is not None else self.retry_backoff * attempt
                    next_waited = self._consume_retry_wait(wait_seconds, request_waited)
                    if next_waited is None:
                        logger.warning(
                            "%s",
                            safe_diagnostic(
                                provider="oura",
                                operation="request",
                                status=response.status_code,
                                attempt=attempt,
                            ),
                        )
                        budget_exceeded_response = response
                    else:
                        request_waited = next_waited
                        time.sleep(wait_seconds)
                        attempt += 1
                        continue
                if budget_exceeded_response is None:
                    response.raise_for_status()
                    return response.json()
            except requests.RequestException:
                if attempt < self.max_retries:
                    wait_seconds = self.retry_backoff * attempt
                    next_waited = self._consume_retry_wait(wait_seconds, request_waited)
                    if next_waited is not None:
                        request_waited = next_waited
                        time.sleep(wait_seconds)
                        attempt += 1
                        continue
                raise

            if budget_exceeded_response is not None:
                # 予算超過の HTTPError は except requests.RequestException 外で送出し、再試行しない
                budget_exceeded_response.raise_for_status()
                raise requests.HTTPError(
                    f"Oura API status {budget_exceeded_response.status_code}",
                    response=budget_exceeded_response,
                )

        raise RuntimeError("Oura API リクエストのリトライ上限に達しました")

    def _get(self, endpoint: str, params: Optional[dict] = None) -> dict:
        """APIリクエストを実行"""
        url = f"{self.BASE_URL}/{endpoint}"
        return self._request(url, params)

    def _get_paginated(self, endpoint: str, params: Optional[dict] = None) -> list[dict]:
        """next_token を辿って全ページの dict レコードを取得する（呼び出し元の params は変更しない）"""
        base_params = dict(params) if params else {}
        request_params = dict(base_params)
        items: list[dict] = []
        seen_tokens: set[str] = set()

        for page in range(self.MAX_PAGES):
            payload = self._get(endpoint, request_params)
            if not isinstance(payload, dict):
                break
            raw_items = payload.get("data")
            if isinstance(raw_items, list):
                items.extend(item for item in raw_items if isinstance(item, dict))

            next_token = payload.get("next_token")
            if not isinstance(next_token, str) or not next_token:
                break
            if next_token in seen_tokens:
                logger.warning(
                    "Oura API ページネーションで重複した next_token を検出したため中断します: endpoint=%s",
                    endpoint,
                )
                break
            if page + 1 >= self.MAX_PAGES:
                logger.warning(
                    "Oura API ページネーションが上限(%dページ)に達したため打ち切ります: endpoint=%s",
                    self.MAX_PAGES,
                    endpoint,
                )
                break
            seen_tokens.add(next_token)
            request_params = {**base_params, "next_token": next_token}

        return items

    def _get_range(self, endpoint: str, start_date: date, end_date: date) -> list[dict]:
        """指定期間のデータを一括取得し、data配列を返す"""
        params = {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        }
        return self._get_paginated(endpoint, params)

    def get_sleep_range(self, start_date: date, end_date: date) -> dict[str, dict]:
        """指定期間の睡眠サマリーを取得（日付文字列→データの辞書）"""
        items = self._get_range("daily_sleep", start_date, end_date)
        result: dict[str, dict] = {}
        for item in items:
            day = _valid_day(item)
            if day is not None:
                result[day] = item
        return result

    def get_sleep_details_range(self, start_date: date, end_date: date) -> dict[str, dict]:
        """指定期間の睡眠詳細データを取得（日付文字列→データの辞書）

        日付ごとにlong_sleepを優先して返す。
        """
        # 睡眠は前夜に開始するため、1日前から取得
        params = {
            "start_date": (start_date - timedelta(days=1)).isoformat(),
            "end_date": end_date.isoformat(),
        }
        items = self._get_paginated("sleep", params)

        # 日付ごとにlong_sleepを優先してグループ化
        result: dict[str, dict] = {}
        for item in items:
            day = _valid_day(item)
            if day is None:
                continue
            if day not in result or item.get("type") == "long_sleep":
                result[day] = item
        return result

    def get_sleep(self, target_date: Optional[date] = None) -> Optional[dict]:
        """睡眠データを取得（日次サマリー）"""
        if target_date is None:
            target_date = _jst_today() - timedelta(days=1)

        params = {
            "start_date": target_date.isoformat(),
            "end_date": target_date.isoformat(),
        }

        items = self._get_paginated("daily_sleep", params)
        return items[0] if items else None

    def get_sleep_details(self, target_date: Optional[date] = None) -> Optional[dict]:
        """睡眠の詳細データを取得（実際の睡眠時間など）"""
        if target_date is None:
            target_date = _jst_today() - timedelta(days=1)

        # 睡眠は前夜に開始するため、前日から当日の範囲で検索
        # 例: 12/30の睡眠データ → 12/29夜〜12/30朝 → start=12/29, end=12/30
        params = {
            "start_date": (target_date - timedelta(days=1)).isoformat(),
            "end_date": target_date.isoformat(),
        }

        sleeps = self._get_paginated("sleep", params)
        if sleeps:

            def extract_sleep_date(entry: dict) -> Optional[date]:
                day_value = entry.get("day")
                if isinstance(day_value, str) and day_value:
                    try:
                        return date.fromisoformat(day_value)
                    except ValueError:
                        pass

                for key in ("bedtime_end", "end_datetime"):
                    iso_value = entry.get(key)
                    if not isinstance(iso_value, str) or not iso_value:
                        continue
                    try:
                        dt = datetime.fromisoformat(iso_value.replace("Z", "+00:00"))
                        if dt.tzinfo is not None:
                            dt = dt.astimezone(JST)
                        return dt.date()
                    except ValueError:
                        continue
                return None

            # 対象日の睡眠データを探す（type="long_sleep"がメインの睡眠）
            long_sleeps = [entry for entry in sleeps if entry.get("type") == "long_sleep"]
            for sleep in long_sleeps:
                if extract_sleep_date(sleep) == target_date:
                    return sleep

            if long_sleeps:
                return long_sleeps[0]

            for sleep in sleeps:
                if extract_sleep_date(sleep) == target_date:
                    return sleep

            return sleeps[0]
        return None

    def get_readiness(self, target_date: Optional[date] = None) -> Optional[dict]:
        """Readiness（準備度）データを取得"""
        if target_date is None:
            target_date = _jst_today() - timedelta(days=1)

        params = {
            "start_date": target_date.isoformat(),
            "end_date": target_date.isoformat(),
        }

        items = self._get_paginated("daily_readiness", params)
        return items[0] if items else None

    def get_activity(self, target_date: Optional[date] = None) -> Optional[dict]:
        """活動データを取得"""
        if target_date is None:
            target_date = _jst_today() - timedelta(days=1)

        params = {
            "start_date": target_date.isoformat(),
            "end_date": target_date.isoformat(),
        }

        items = self._get_paginated("daily_activity", params)
        return items[0] if items else None

    def get_personal_info(self) -> dict:
        """ユーザー情報を取得"""
        url = "https://api.ouraring.com/v2/usercollection/personal_info"
        return self._request(url)

    def get_all_daily_data(self, target_date: Optional[date] = None) -> dict:
        """1日分の全データを取得"""
        resolved_date = target_date if target_date is not None else _jst_today() - timedelta(days=1)
        return {
            "sleep": self.get_sleep(resolved_date),
            "sleep_details": self.get_sleep_details(resolved_date),
            "readiness": self.get_readiness(resolved_date),
            "activity": self.get_activity(resolved_date),
            "date": resolved_date.isoformat(),
        }

    def get_heart_rate(self, target_date: Optional[date] = None) -> list[dict]:
        """心拍数データを取得（HRV含む）"""
        if target_date is None:
            target_date = _jst_today()

        params = {
            "start_datetime": f"{target_date.isoformat()}T00:00:00+09:00",
            "end_datetime": f"{target_date.isoformat()}T23:59:59+09:00",
        }

        return self._get_paginated("heartrate", params)

    def get_workout(self, target_date: Optional[date] = None) -> list[dict]:
        """ワークアウトデータを取得"""
        if target_date is None:
            target_date = _jst_today()

        params = {
            "start_date": target_date.isoformat(),
            "end_date": target_date.isoformat(),
        }

        return self._get_paginated("workout", params)

    def get_workouts_range(self, start_date: date, end_date: date) -> list[dict]:
        """期間指定でワークアウトデータを取得"""
        params = {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        }

        return self._get_paginated("workout", params)

    def _build_period_data(self, start_date: date, end_date: date) -> dict:
        """指定期間のsleep/readiness/activityデータを一括取得して整形する"""
        # 3エンドポイントを各1回ずつ呼び出し（ループ呼び出しの代わり）
        sleep_list = self._get_range("daily_sleep", start_date, end_date)
        readiness_list = self._get_range("daily_readiness", start_date, end_date)
        activity_list = self._get_range("daily_activity", start_date, end_date)

        # 有効な day フィールドでのみインデックス化
        sleep_by_day = {day: item for item in sleep_list if (day := _valid_day(item)) is not None}
        readiness_by_day = {day: item for item in readiness_list if (day := _valid_day(item)) is not None}
        activity_by_day = {day: item for item in activity_list if (day := _valid_day(item)) is not None}

        # 日別データを構築
        sleep_scores: list[int] = []
        readiness_scores: list[int] = []
        activity_scores: list[int] = []
        steps_list: list[int] = []
        daily_data: list[dict] = []

        current = start_date
        while current <= end_date:
            day_str = current.isoformat()
            sleep = sleep_by_day.get(day_str)
            readiness = readiness_by_day.get(day_str)
            activity = activity_by_day.get(day_str)

            sleep_score = sleep.get("score") if sleep else None
            readiness_score = readiness.get("score") if readiness else None
            activity_score = activity.get("score") if activity else None
            steps = activity.get("steps") if activity else None

            day_data = {
                "date": day_str,
                "sleep_score": sleep_score,
                "readiness_score": readiness_score,
                "activity_score": activity_score,
                "steps": steps,
            }
            daily_data.append(day_data)

            if sleep_score is not None:
                sleep_scores.append(sleep_score)
            if readiness_score is not None:
                readiness_scores.append(readiness_score)
            if activity_score is not None:
                activity_scores.append(activity_score)
            # D8: リング未装着日との互換性を保つため steps=0 は従来通り平均集計から除外する
            if steps is not None and steps > 0:
                steps_list.append(steps)

            current += timedelta(days=1)

        return {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "daily_data": daily_data,
            "sleep_scores": sleep_scores,
            "readiness_scores": readiness_scores,
            "activity_scores": activity_scores,
            "steps_list": steps_list,
        }

    def get_weekly_data(self, end_date: Optional[date] = None) -> dict:
        """過去7日間のデータを取得"""
        if end_date is None:
            end_date = _jst_today()
        start_date = end_date - timedelta(days=6)

        period = self._build_period_data(start_date, end_date)
        sleep_scores = period["sleep_scores"]
        readiness_scores = period["readiness_scores"]
        activity_scores = period["activity_scores"]
        steps_list = period["steps_list"]

        return {
            "start_date": period["start_date"],
            "end_date": period["end_date"],
            "daily_data": period["daily_data"],
            "averages": {
                "sleep": sum(sleep_scores) / len(sleep_scores) if sleep_scores else None,
                "readiness": sum(readiness_scores) / len(readiness_scores) if readiness_scores else None,
                "activity": sum(activity_scores) / len(activity_scores) if activity_scores else None,
                "steps": sum(steps_list) / len(steps_list) if steps_list else None,
            },
            "totals": {
                "steps": sum(steps_list) if steps_list else 0,
            },
        }

    def get_daily_stress(self, target_date: Optional[date] = None) -> Optional[dict]:
        """日次ストレスデータを取得"""
        if target_date is None:
            target_date = _jst_today()

        params = {
            "start_date": target_date.isoformat(),
            "end_date": target_date.isoformat(),
        }

        try:
            items = self._get_paginated("daily_stress", params)
            if items:
                return items[0]
        except requests.RequestException as exc:
            logger.warning("%s", safe_diagnostic(exc, provider="oura", operation="stress"))
        return None

    def get_monthly_data(self, end_date: Optional[date] = None, days: int = 30) -> dict:
        """過去N日間のデータを取得（月間サマリー用）"""
        if end_date is None:
            end_date = _jst_today()
        start_date = end_date - timedelta(days=days - 1)

        period = self._build_period_data(start_date, end_date)
        sleep_scores = period["sleep_scores"]
        readiness_scores = period["readiness_scores"]
        activity_scores = period["activity_scores"]
        steps_list = period["steps_list"]

        def calc_stats(scores: list) -> dict:
            if not scores:
                return {"avg": None, "min": None, "max": None, "count": 0}
            return {
                "avg": sum(scores) / len(scores),
                "min": min(scores),
                "max": max(scores),
                "count": len(scores),
            }

        return {
            "start_date": period["start_date"],
            "end_date": period["end_date"],
            "days": days,
            "daily_data": period["daily_data"],
            "stats": {
                "sleep": calc_stats(sleep_scores),
                "readiness": calc_stats(readiness_scores),
                "activity": calc_stats(activity_scores),
                "steps": calc_stats(steps_list),
            },
            "totals": {
                "steps": sum(steps_list) if steps_list else 0,
            },
        }
